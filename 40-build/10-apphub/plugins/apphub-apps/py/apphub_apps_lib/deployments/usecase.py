"""部署用例（P6）：清单预览、加入/解绑托管服务、服务目录合并与卸载。

关键规则：
- `augment_config(config)` 在基线+本地合并后的 `ConsoleConfig` 上追加托管服务。
  与手工/基线条目 id 冲突时丢弃并记警告，绝不覆盖；重复调用结果一致（幂等）；
- 加入服务前整组校验：任何一项冲突/无效则整组不写；写 bindings 后调用注入的
  `reload_config`，失败把本次新增的绑定全部回滚并抛 `CODE_DEPLOY_CONFLICT`；
- 解绑 / 卸载前先停相关运行中服务：有 supervisor 且提供 `stop()` 就调
  `supervisor.stop(service_id)`（复用 ProcessSupervisor 的崩溃安全待停止落盘），
  否则回退到注入的 `stop_service` 回调；
- 卸载引用型永不删原文件；托管型只删安装清单内且 sha256 未变的程序文件，
  安装后新增/修改的文件（用户数据）默认保留并返回清单，`remove_user_data=true`
  才删除。
"""

from __future__ import annotations

import dataclasses
import json
import time
import types
import uuid
from pathlib import Path
from typing import Any, Callable

from apphub_apps_lib.publishing import archive as package_io
from apphub_apps_lib.deployments import manifest as manifest_mod
from apphub_apps_lib.deployments.manifest import BundleManifest, BundleService
from apphub_apps_lib.deployments.storage import DeploymentStore
from apphub.application.shared.errors import (
    CODE_APP_NOT_FOUND,
    CODE_BAD_REQUEST,
    CODE_DEPLOY_CONFLICT,
    CODE_DEPLOY_MANIFEST,
    CODE_NOT_FOUND,
    CODE_NOT_RUNNING,
    CODE_PLUGIN_NOT_ENABLED,
    AppError,
)

RUNNING_STATUSES = frozenset({"starting", "running", "stopping"})

# 服务插件（apphub-services）未启用/未激活时，部署写操作给出的统一提示（6025）。
SERVICE_PLUGIN_MISSING_MESSAGE = (
    "服务插件未启用：无法停用/重载托管服务，请先启用「服务和进程」插件"
)


class DeploymentService:
    def __init__(
        self,
        store,
        paths,
        reload_config: Callable[[], Any] | None = None,
        supervisor: Any | None = None,
        stop_service: Callable[[str], Any] | None = None,
        service_control: Any | None = None,
        update_bindings_callback: Callable[[], Any] | None = None,
        install_lookup: Callable[[str], dict[str, Any] | None] | None = None,
        config_provider: Callable[[], Any] | None = None,
        clock: Callable[[], float] = time.time,
        plugin_bridge: Any | None = None,
    ) -> None:
        """构造部署用例。

        - store：`SqliteStore`（读 installs / 写 bindings）；
        - paths：`AppPaths`（保持与其它用例一致的构造形状，当前用例不直接写它）；
        - reload_config：无参可调用，写入 bindings 后触发「重载并注入托管服务」；
        - supervisor：现有 `Supervisor`（只读 `services()`、`service(id)`，停止用 `stop(id)`）；
        - stop_service：没有 supervisor 时的停止回调 `stop_service(service_id)`；
        - service_control：跨插件 `apphub.service-control` 端口（Task 6.2 正式口径）。
          提供时优先级最高：停服务走 `stop(service_id)`、查运行走 `is_running(service_id)`、
          重载走 `reload_from_overlay()`；不存在时回退旧的 supervisor / stop_service /
          reload_config 回调（兼容迁入的单元测试）；两者都没有的写操作回 6025。
        - 优先级：service_control > supervisor/stop_service/reload_config。
        - update_bindings_callback：绑定变更后的可选通知（无参可调用）；
        - install_lookup：可选安装查询回调，缺省读 `installs` 表；
        - config_provider：无 supervisor 时用于查冲突条目的当前配置提供者；
        - clock：可注入时钟（测试用）。
        """
        self._store = store
        self._paths = paths
        self._dstore = DeploymentStore(store)
        self._reload_config = reload_config
        self._supervisor = supervisor
        self._stop_service = stop_service
        self._service_control = service_control
        self._update_bindings_callback = update_bindings_callback
        self._install_lookup = install_lookup
        self._config_provider = config_provider
        self._clock = clock
        # P7 预留：卸载完成后通知插件包桥（默认 None）。
        self._plugin_bridge = plugin_bridge

    def _bridge_call(self, method: str, *args, **kwargs):
        """调用 P7 插件包桥（可选）；桥异常不打断部署主流程。"""
        bridge = self._plugin_bridge
        fn = getattr(bridge, method, None) if bridge is not None else None
        if not callable(fn):
            return None
        try:
            return fn(*args, **kwargs)
        except Exception:  # noqa: BLE001
            return None

    # ------------------------------------------------------------- 端口与兼容判定

    def _has_legacy_control(self) -> bool:
        """是否仍配置了旧回调（supervisor / stop_service / reload_config）。

        迁入的单元测试有的只传 supervisor、有的只传 reload_config；只要有任一项，
        就沿用旧回调语义，不把它们误判成「服务插件未启用」。
        """
        return any(
            item is not None
            for item in (self._supervisor, self._stop_service, self._reload_config)
        )

    @staticmethod
    def _require_service_plugin() -> AppError:
        return AppError(CODE_PLUGIN_NOT_ENABLED, SERVICE_PLUGIN_MISSING_MESSAGE)

    def _now(self) -> float:
        return float(self._clock())

    # ------------------------------------------------------------- 安装记录查询

    def _lookup_install(self, install_id: str) -> dict[str, Any] | None:
        if self._install_lookup is not None:
            return self._install_lookup(install_id)
        return self._dstore.find_install(install_id)

    def _require_install(self, app_id: str, install_id: str) -> dict[str, Any]:
        ident = str(install_id or "").strip()
        if not ident:
            raise AppError(CODE_BAD_REQUEST, "install_id 不能为空", field="install_id")
        install = self._lookup_install(ident)
        if not install:
            raise AppError(CODE_APP_NOT_FOUND, f"安装不存在：{ident}", field="install_id")
        install_app = str(install.get("app_id") or "").strip()
        wanted = str(app_id or "").strip()
        if wanted and install_app and install_app != wanted:
            raise AppError(
                CODE_APP_NOT_FOUND,
                f"安装 {ident} 不属于应用 {wanted}",
                field="app_id",
            )
        return install

    def _current_specs(self) -> dict[str, Any]:
        """当前生效的条目定义（用于判断手工/基线条目冲突）。

        正式链路（service_control）若提供可选方法 `current_specs()` 就用它拿当前
        生效条目；缺失/失败时退回旧 supervisor / config_provider 逻辑（可为空）——
        预览与静态合并不需要服务插件才能工作。
        """
        control = self._service_control
        if control is not None:
            try:
                fn = getattr(control, "current_specs", None)
                if callable(fn):
                    specs = fn()
                    if isinstance(specs, dict):
                        return dict(specs)
                    return {spec.id: spec for spec in (specs or ())}
            except Exception:  # noqa: BLE001 - 服务插件未启用/缺方法，退回旧逻辑
                pass
        sup = self._supervisor
        if sup is not None:
            fn = getattr(sup, "services", None)
            if callable(fn):
                try:
                    return {spec.id: spec for spec in fn()}
                except Exception:  # noqa: BLE001 - 只读探测失败按无冲突处理
                    pass
        if self._config_provider is not None:
            try:
                config = self._config_provider()
                return {spec.id: spec for spec in getattr(config, "services", ())}
            except Exception:  # noqa: BLE001
                pass
        if self._reload_config is not None:
            # 没装配 supervisor 时，若宿主把 reload_config 配成「返回 ConsoleConfig」，
            # 也拿它只读判断一次手工条目冲突。
            try:
                config = self._reload_config()
                return {spec.id: spec for spec in getattr(config, "services", ())}
            except Exception:  # noqa: BLE001
                pass
        return {}

    @staticmethod
    def _replace_config(config, *, services: tuple, warnings: tuple):
        """按新 services/warnings 生成合并后的配置对象。

        旧组合根传的是 `ConsoleConfig` dataclass，继续用 `dataclasses.replace`
        保持字段完整；覆盖层端口传的是轻量 `SimpleNamespace`（不是 dataclass），
        这里按属性浅拷贝构造同形状对象，保证 `augment_specs` 可复用同一合并逻辑。
        """
        if dataclasses.is_dataclass(config):
            return dataclasses.replace(
                config, services=services, warnings=warnings
            )
        attrs = dict(vars(config))
        attrs["services"] = services
        attrs["warnings"] = warnings
        return types.SimpleNamespace(**attrs)

    # ------------------------------------------------------------- 配置合并（幂等）

    @staticmethod
    def _add_warning(warnings: list[str], message: str) -> None:
        if message and message not in warnings:
            warnings.append(message)

    def augment_config(self, config):
        """把已绑定托管服务合并进 ConsoleConfig；与手工条目冲突时不覆盖并记警告。"""
        existing = list(getattr(config, "services", ()) or ())
        protected = {
            spec.id for spec in existing if not str(getattr(spec, "managed_by_app", "") or "")
        }
        warnings = list(getattr(config, "warnings", ()) or ())

        install_cache: dict[str, dict[str, Any] | None] = {}
        manifest_cache: dict[str, tuple[BundleManifest | None, str]] = {}
        managed: dict[str, Any] = {}
        order: list[str] = []

        for binding in self._dstore.list_bindings():
            store_service_id = str(binding.get("service_id") or "")
            install_id = str(binding.get("install_id") or "")
            bundle_service_id = str(binding.get("bundle_service_id") or "")
            if not store_service_id or not install_id or not bundle_service_id:
                continue
            if install_id not in install_cache:
                install_cache[install_id] = self._lookup_install(install_id)
            install = install_cache[install_id]
            if not install:
                self._add_warning(
                    warnings,
                    f"托管服务 {store_service_id} 对应的安装记录不存在，已跳过",
                )
                continue
            root = Path(str(install.get("install_path") or ""))
            cache_key = str(root)
            if cache_key not in manifest_cache:
                if not root.is_dir():
                    manifest_cache[cache_key] = (None, f"安装目录不存在：{root}")
                else:
                    try:
                        manifest_cache[cache_key] = (manifest_mod.load_bundle_manifest(root), "")
                    except AppError as exc:
                        manifest_cache[cache_key] = (None, exc.message)
            parsed, error = manifest_cache[cache_key]
            if parsed is None:
                self._add_warning(
                    warnings,
                    f"托管服务 {store_service_id} 无法读取清单，已跳过：{error or '没有 apphub.yaml'}",
                )
                continue
            bundle = parsed.service(bundle_service_id)
            if bundle is None:
                self._add_warning(
                    warnings,
                    f"托管服务 {store_service_id} 在清单里已不存在（{bundle_service_id}），已跳过",
                )
                continue
            spec = parsed.to_service_spec(bundle)
            # 把绑定归属补进运行时定义：服务视图（/api/services）据此展示「来自应用」并支持一键解绑。
            # `managed_by_app` 必须是应用记录 id（`/api/apps/{app_id}` 用的那个），不是清单里的 appId。
            spec = dataclasses.replace(
                spec,
                managed_by_app=str(install.get("app_id") or ""),
                managed_install_id=install_id,
                managed_bundle_service_id=bundle_service_id,
            )
            if spec.id in protected:
                self._add_warning(
                    warnings,
                    f"托管服务与现有服务条目 id 冲突，已跳过：{spec.id}",
                )
                continue
            if spec.id in managed:
                continue
            managed[spec.id] = spec
            order.append(spec.id)

        # 保留原有非托管条目（顺序不变），托管条目统一按绑定顺序追加。
        # 传入的 config 若已经包含托管条目（重复调用 augment），这里会按当前绑定重算，
        # 结果与第一次完全一致，因而幂等。
        merged = [spec for spec in existing if spec.id in protected]
        for service_id in order:
            merged.append(managed[service_id])
        return self._replace_config(
            config,
            services=tuple(merged),
            warnings=tuple(warnings),
        )

    # ------------------------------------------------------------- 服务可用性 / 冲突判定

    def _assess_service(
        self,
        parsed: BundleManifest,
        bundle: BundleService,
        *,
        install_id: str,
        existing_specs: dict[str, Any],
        all_bindings: dict[str, dict[str, Any]],
    ) -> tuple[str, str]:
        invalid_reasons: list[str] = []
        for mode in bundle.modes.values():
            if not mode.executable_path.is_file():
                invalid_reasons.append(
                    f"入口文件不存在：{mode.executable}（{mode.key}）"
                )
            if not mode.cwd_path.is_dir():
                invalid_reasons.append(f"工作目录不存在：{mode.cwd}（{mode.key}）")
        if invalid_reasons:
            return "invalid", "；".join(invalid_reasons)

        spec_id = parsed.stable_service_id(bundle.id)
        binding = all_bindings.get(spec_id)
        if binding is not None and str(binding.get("install_id") or "") != install_id:
            return "conflict", f"服务 id 已被其他安装绑定：{spec_id}"
        existing = existing_specs.get(spec_id)
        if existing is not None:
            managed_by = str(getattr(existing, "managed_by_app", "") or "")
            if not managed_by:
                return "conflict", f"与现有服务条目冲突：{spec_id}"
            # 现有托管项属于本次同一安装（重复预览/补加）不算冲突；按安装身份比较，
            # 不能拿记录 app_id 去比清单里的 appId（导入名与清单 appId 可以不同）。
            existing_install = str(getattr(existing, "managed_install_id", "") or "")
            if existing_install:
                if existing_install != install_id:
                    return "conflict", f"服务 id 已被其他安装占用：{spec_id}"
            elif managed_by != parsed.app_id:
                return "conflict", f"服务 id 已被其他应用占用：{spec_id}"
        return "available", ""

    def _bundle_overview(
        self,
        root: Path,
        *,
        install_id: str,
        existing_specs: dict[str, Any],
        all_bindings: dict[str, dict[str, Any]],
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        if not root.is_dir():
            return (
                {"present": False, "path": "", "error": f"安装目录不存在：{root}"},
                [],
            )
        yaml_path, yml_path = manifest_mod.manifest_files(root)
        if yaml_path is None and yml_path is None:
            return {"present": False, "path": "", "error": ""}, []
        shown_path = str(yaml_path or yml_path)
        try:
            parsed = manifest_mod.load_bundle_manifest(root)
        except AppError as exc:
            return {"present": True, "path": shown_path, "error": exc.message}, []
        if parsed is None:
            return {"present": False, "path": "", "error": ""}, []

        services: list[dict[str, Any]] = []
        for bundle in parsed.services:
            spec_id = parsed.stable_service_id(bundle.id)
            binding = all_bindings.get(spec_id)
            bound = bool(
                binding is not None
                and str(binding.get("install_id") or "") == str(install_id)
            )
            status, reason = self._assess_service(
                parsed,
                bundle,
                install_id=install_id,
                existing_specs=existing_specs,
                all_bindings=all_bindings,
            )
            services.append(
                {
                    "bundle_service_id": bundle.id,
                    "service_id": spec_id,
                    "label": bundle.label,
                    "group": bundle.group,
                    "default_mode": bundle.default_mode,
                    "modes": [mode.to_view() for mode in bundle.modes.values()],
                    "status": status,
                    "reason": reason,
                    "bound": bound,
                }
            )
        return (
            {"present": True, "path": str(parsed.path or shown_path), "error": ""},
            services,
        )

    # ------------------------------------------------------------- 预览 / 加入 / 解绑

    def preview(self, app_id: str, install_id: str) -> dict[str, Any]:
        """部署预览：返回 `{bundle, services}`（见契约 §5）。"""
        install = self._require_install(app_id, install_id)
        ident = str(install.get("id") or install_id)
        root = Path(str(install.get("install_path") or ""))
        existing_specs = self._current_specs()
        all_bindings = {row["service_id"]: row for row in self._dstore.list_bindings()}
        bundle_info, services = self._bundle_overview(
            root,
            install_id=ident,
            existing_specs=existing_specs,
            all_bindings=all_bindings,
        )
        return {"bundle": bundle_info, "services": services}

    # 兼容别名（MCP/宿主可能按端点语义命名调用）
    def list_deployments(self, app_id: str, install_id: str) -> dict[str, Any]:
        return self.preview(app_id, install_id)

    deployments = preview

    def _reload_or_raise(self) -> Any:
        if self._service_control is not None:
            try:
                return self._service_control.reload_from_overlay()
            except AppError as exc:
                # 服务插件未启用必须原样回 6025，不能包成部署冲突让前端误判。
                if exc.code == CODE_PLUGIN_NOT_ENABLED:
                    raise
                raise AppError(
                    CODE_DEPLOY_CONFLICT,
                    f"重新加载配置失败，已回滚：{exc.message}",
                    field="reload",
                ) from exc
            except Exception as exc:  # noqa: BLE001
                raise AppError(
                    CODE_DEPLOY_CONFLICT,
                    f"重新加载配置失败，已回滚：{exc}",
                    field="reload",
                ) from exc
        if self._reload_config is None:
            if self._has_legacy_control():
                # 旧测试只传了 supervisor/stop_service 且没有重载回调：沿用旧行为不重载。
                return None
            # 既没有服务插件控制端口，也没有旧回调：写操作无法生效，明确回 6025。
            raise self._require_service_plugin()
        try:
            return self._reload_config()
        except AppError as exc:
            raise AppError(
                CODE_DEPLOY_CONFLICT,
                f"重新加载配置失败，已回滚：{exc.message}",
                field="reload",
            ) from exc
        except Exception as exc:  # noqa: BLE001
            raise AppError(
                CODE_DEPLOY_CONFLICT,
                f"重新加载配置失败，已回滚：{exc}",
                field="reload",
            ) from exc

    def add(self, app_id: str, install_id: str, service_ids: list[str]) -> dict[str, Any]:
        """把选中的包内服务整组加入服务目录。"""
        install = self._require_install(app_id, install_id)
        ident = str(install.get("id") or install_id)
        root = Path(str(install.get("install_path") or ""))
        if not root.is_dir():
            raise AppError(CODE_DEPLOY_MANIFEST, f"安装目录不存在：{root}", field="install_id")
        parsed = manifest_mod.load_bundle_manifest(root)
        if parsed is None:
            raise AppError(
                CODE_DEPLOY_MANIFEST,
                "安装目录没有 apphub.yaml / apphub.yml 清单",
                field="manifest",
            )
        if not isinstance(service_ids, (list, tuple)) or not service_ids:
            raise AppError(CODE_BAD_REQUEST, "service_ids 不能为空", field="service_ids")
        requested: list[str] = []
        for raw in service_ids:
            sid = str(raw or "").strip()
            if sid and sid not in requested:
                requested.append(sid)
        if not requested:
            raise AppError(CODE_BAD_REQUEST, "service_ids 不能为空", field="service_ids")

        existing_specs = self._current_specs()
        all_bindings = {row["service_id"]: row for row in self._dstore.list_bindings()}
        added: list[str] = []
        skipped: list[str] = []
        conflicts: list[dict[str, str]] = []
        new_rows: list[dict[str, Any]] = []
        now = self._now()

        for bundle_id in requested:
            bundle = parsed.service(bundle_id)
            if bundle is None:
                raise AppError(
                    CODE_DEPLOY_CONFLICT,
                    f"清单里没有服务：{bundle_id}",
                    field="service_ids",
                )
            spec_id = parsed.stable_service_id(bundle_id)
            current_binding = all_bindings.get(spec_id)
            if current_binding is not None and str(current_binding.get("install_id") or "") == ident:
                skipped.append(spec_id)
                continue
            status, reason = self._assess_service(
                parsed,
                bundle,
                install_id=ident,
                existing_specs=existing_specs,
                all_bindings=all_bindings,
            )
            if status != "available":
                conflicts.append(
                    {
                        "bundle_service_id": bundle_id,
                        "service_id": spec_id,
                        "reason": reason,
                    }
                )
                continue
            new_rows.append(
                {
                    "service_id": spec_id,
                    "install_id": ident,
                    "app_id": parsed.app_id,
                    "bundle_service_id": bundle_id,
                    "definition_fingerprint": parsed.fingerprint,
                    "mode": bundle.default_mode,
                    "created_at": now,
                    "updated_at": now,
                }
            )
            added.append(spec_id)

        if conflicts:
            # 整组校验：有一项冲突就一项都不加
            return {"added": [], "skipped": skipped, "conflicts": conflicts}
        if not new_rows:
            return {"added": [], "skipped": skipped, "conflicts": []}

        self._dstore.insert_bindings(new_rows)
        try:
            if self._update_bindings_callback is not None:
                self._update_bindings_callback()
            self._reload_or_raise()
        except Exception as exc:
            for row in new_rows:
                self._dstore.delete_binding(row["service_id"])
            if isinstance(exc, AppError):
                raise
            raise AppError(
                CODE_DEPLOY_CONFLICT,
                f"重新加载配置失败，已回滚：{exc}",
                field="reload",
            ) from exc
        return {"added": added, "skipped": skipped, "conflicts": []}

    def add_deployments(
        self, app_id: str, install_id: str, service_ids: list[str]
    ) -> dict[str, Any]:
        return self.add(app_id, install_id, service_ids)

    def remove(
        self,
        app_id: str,
        install_id: str,
        bundle_service_id: str,
        *,
        stop: bool = True,
    ) -> dict[str, Any]:
        """解绑单个包内服务：先停运行中进程（可选），再删绑定并重载。"""
        install = self._require_install(app_id, install_id)
        ident = str(install.get("id") or install_id)
        bundle_id = str(bundle_service_id or "").strip()
        if not bundle_id:
            raise AppError(CODE_BAD_REQUEST, "bundle_service_id 不能为空", field="bundle_service_id")
        binding = self._dstore.find_binding(ident, bundle_id)
        if binding is None:
            # 也允许直接传监督器稳定 ID
            candidate = self._dstore.get_binding(bundle_id)
            if candidate is not None and str(candidate.get("install_id") or "") == ident:
                binding = candidate
        if binding is None:
            raise AppError(
                CODE_NOT_FOUND,
                f"该安装未绑定服务：{bundle_id}",
                field="bundle_service_id",
            )
        service_id = str(binding["service_id"])
        stopped = False
        if stop:
            stopped = self._stop_one(service_id)
        self._dstore.delete_binding(service_id)
        try:
            if self._update_bindings_callback is not None:
                self._update_bindings_callback()
            self._reload_or_raise()
        except Exception as exc:
            self._dstore.restore_bindings([binding])
            if isinstance(exc, AppError):
                raise
            raise AppError(
                CODE_DEPLOY_CONFLICT,
                f"重新加载配置失败，已回滚：{exc}",
                field="reload",
            ) from exc
        return {"removed": True, "stopped": bool(stopped)}

    def remove_deployment(
        self,
        app_id: str,
        install_id: str,
        bundle_service_id: str,
        *,
        stop: bool = True,
    ) -> dict[str, Any]:
        return self.remove(app_id, install_id, bundle_service_id, stop=stop)

    # ------------------------------------------------------------- 停止服务

    @staticmethod
    def _running_view(view: dict[str, Any]) -> bool:
        status = str(view.get("status") or "")
        return status in RUNNING_STATUSES or view.get("pid") is not None

    def _is_service_running(self, service_id: str) -> bool:
        control = self._service_control
        if control is not None:
            probe = getattr(control, "is_running", None)
            if callable(probe):
                try:
                    return bool(probe(service_id))
                except Exception:  # noqa: BLE001 - 服务插件未启用/条目已删按未运行处理
                    return False
        sup = self._supervisor
        if sup is None:
            return False
        probe = getattr(sup, "service", None)
        if callable(probe):
            try:
                view = probe(service_id)
            except Exception:  # noqa: BLE001 - 不在清单里等
                return False
            if isinstance(view, dict):
                return self._running_view(view)
        return False

    def _stop_one(self, service_id: str) -> bool:
        control = self._service_control
        if control is not None:
            # 正式链路：调服务插件控制端口。AppError 原样上抛（含 6025 / 停不掉），
            # 成功返回 True；返回 dict 且状态仍是 running 视为没停住（返回 False）。
            try:
                result = control.stop(service_id)
            except AppError as exc:
                # 保留旧语义：服务本来就没在运行不算失败（否则解绑一个已停止的
                # 托管服务会被 6009 拦住）；其余 AppError 原样上抛。
                if exc.code == CODE_NOT_RUNNING:
                    return False
                raise
            if isinstance(result, dict) and str(result.get("status") or "") == "running":
                return False
            return True
        if not self._has_legacy_control():
            # 没有控制端口也没有旧回调：停服务动作无法执行，明确回 6025。
            raise self._require_service_plugin()
        sup = self._supervisor
        if sup is not None:
            stop_fn = getattr(sup, "stop", None)
            if callable(stop_fn):
                probe = getattr(sup, "service", None)
                if callable(probe):
                    try:
                        view = probe(service_id)
                    except Exception:  # noqa: BLE001
                        view = None
                    if isinstance(view, dict) and not self._running_view(view):
                        return False
                try:
                    stop_fn(service_id)
                    return True
                except AppError as exc:
                    if exc.code == CODE_NOT_RUNNING:
                        return False
                    raise
        if self._stop_service is not None:
            try:
                result = self._stop_service(service_id)
            except AppError as exc:
                if exc.code == CODE_NOT_RUNNING:
                    return False
                raise
            return True if result is None else bool(result)
        return False

    # ------------------------------------------------------------- 卸载

    def uninstall_preview(self, app_id: str, install_id: str) -> dict[str, Any]:
        """卸载预览：受影响的服务、将删的未修改程序文件、默认保留的用户数据。"""
        install = self._require_install(app_id, install_id)
        ident = str(install.get("id") or install_id)
        root = Path(str(install.get("install_path") or ""))
        kind = str(install.get("kind") or "reference")
        bindings = self._dstore.bindings_for_install(ident)

        parsed: BundleManifest | None = None
        if root.is_dir():
            try:
                parsed = manifest_mod.load_bundle_manifest(root)
            except AppError:
                parsed = None
        services: list[dict[str, Any]] = []
        for binding in bindings:
            service_id = str(binding.get("service_id") or "")
            bundle = parsed.service(str(binding.get("bundle_service_id") or "")) if parsed else None
            services.append(
                {
                    "service_id": service_id,
                    "label": bundle.label if bundle is not None else service_id,
                    "running": self._is_service_running(service_id),
                }
            )

        if kind == "reference":
            files: list[str] = []
            kept: list[str] = []
        else:
            manifest_map = package_io.parse_install_manifest(install.get("manifest_json"))
            diff = package_io.diff_install_files(root, manifest_map) if root.is_dir() else {
                "program": [],
                "kept": [],
                "missing": [],
                "all": [],
            }
            files = list(diff["program"])
            kept = list(diff["kept"])
        return {
            "kind": kind,
            "install_id": ident,
            "services": services,
            "files": files,
            "kept_user_data": kept,
        }

    def uninstall(
        self,
        app_id: str,
        install_id: str,
        *,
        stop_services: bool = True,
        remove_files: bool = True,
        remove_user_data: bool = False,
        _op_id: str | None = None,
    ) -> dict[str, Any]:
        """卸载一个安装：停服务 -> 解绑并重载 -> 删可确认归属的程序文件 -> 清理记录。"""
        install = self._require_install(app_id, install_id)
        ident = str(install.get("id") or install_id)
        root = Path(str(install.get("install_path") or ""))
        kind = str(install.get("kind") or "reference")
        bindings = self._dstore.bindings_for_install(ident)
        manifest_map = package_io.parse_install_manifest(install.get("manifest_json"))
        preview = self.uninstall_preview(app_id, ident)
        errors: list[str] = []
        # 先落操作阶段：卸载跨多个提交点，崩溃后启动时可由 recover_operations 续跑。
        op_id = _op_id or uuid.uuid4().hex
        if _op_id is None:
            self._dstore.start_operation(
                op_id,
                "uninstall",
                {
                    "app_id": app_id,
                    "install_id": ident,
                    "stop_services": bool(stop_services),
                    "remove_files": bool(remove_files),
                    "remove_user_data": bool(remove_user_data),
                },
                now=self._clock(),
            )
        self._dstore.update_operation(op_id, "stopping", now=self._clock())

        # 1) 先停相关运行中服务；任一停不下来就中止，保留绑定与文件
        if stop_services:
            for binding in bindings:
                service_id = str(binding.get("service_id") or "")
                try:
                    self._stop_one(service_id)
                except AppError as exc:
                    if exc.code == CODE_PLUGIN_NOT_ENABLED:
                        # 服务插件未启用时卸载绑定必须明确回 6025（不能悄悄跳过停服务）。
                        self._dstore.update_operation(
                            op_id, "failed", error=exc.message, now=self._clock()
                        )
                        raise
                    errors.append(f"{service_id}: {exc.message}")
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{service_id}: {exc}")
            if errors:
                self._dstore.update_operation(
                    op_id, "failed", error="；".join(errors), now=self._clock()
                )
                return {
                    "removed_services": [],
                    "removed_files": 0,
                    "kept_user_data": preview["kept_user_data"],
                    "errors": errors,
                }

        # 2) 删除绑定并重载配置；失败恢复绑定
        self._dstore.update_operation(op_id, "unbinding", now=self._clock())
        removed_services: list[str] = []
        if bindings:
            for binding in bindings:
                self._dstore.delete_binding(str(binding["service_id"]))
                removed_services.append(str(binding["service_id"]))
            try:
                if self._update_bindings_callback is not None:
                    self._update_bindings_callback()
                self._reload_or_raise()
            except Exception as exc:  # noqa: BLE001
                self._dstore.restore_bindings(bindings)
                if isinstance(exc, AppError) and exc.code == CODE_PLUGIN_NOT_ENABLED:
                    self._dstore.update_operation(
                        op_id, "failed", error=exc.message, now=self._clock()
                    )
                    raise
                message = getattr(exc, "message", str(exc))
                errors.append(f"重新加载配置失败，已恢复绑定：{message}")
                self._dstore.update_operation(
                    op_id, "failed", error="；".join(errors), now=self._clock()
                )
                return {
                    "removed_services": [],
                    "removed_files": 0,
                    "kept_user_data": preview["kept_user_data"],
                    "errors": errors,
                }

        # 3) 文件处理：引用型永不删原文件；托管型只删清单内未修改的程序文件
        self._dstore.update_operation(op_id, "cleaning", now=self._clock())
        removed_files = 0
        kept_user_data = list(preview["kept_user_data"])
        if kind == "reference":
            removed_files = 0
            kept_user_data = []
        elif remove_files and root.is_dir():
            diff = package_io.diff_install_files(root, manifest_map)
            targets = list(diff["program"])
            if remove_user_data:
                targets.extend(diff["kept"])
            root_resolved = root.resolve()
            for rel in targets:
                full = root / rel
                try:
                    full.resolve().relative_to(root_resolved)
                except (OSError, ValueError):
                    continue
                if full.is_symlink() or not full.is_file():
                    continue
                try:
                    full.unlink()
                    removed_files += 1
                except OSError as exc:
                    errors.append(f"删除文件失败 {rel}: {exc}")
            if remove_user_data:
                kept_user_data = []
            try:
                package_io.prune_empty_dirs(root, remove_root=False)
                if root.is_dir() and not any(root.iterdir()):
                    root.rmdir()
            except OSError:
                pass

        # 4) 清理安装记录（文件删除有失败时保留记录，便于排查/重试）
        if not errors:
            self._dstore.remove_install_record(ident, str(install.get("app_id") or app_id))
            self._dstore.update_operation(op_id, "done", now=self._clock())
            self._bridge_call(
                "on_install_uninstalled",
                str(install.get("app_id") or app_id),
                ident,
            )
        else:
            self._dstore.update_operation(
                op_id, "failed", error="；".join(errors), now=self._clock()
            )
        return {
            "removed_services": removed_services,
            "removed_files": removed_files,
            "kept_user_data": kept_user_data,
            "errors": errors,
        }

    def recover_operations(self) -> list[dict[str, Any]]:
        """启动时续跑未完成的卸载操作（不影响主流程启动；异常只标 failed 不抛出）。"""
        results: list[dict[str, Any]] = []
        for op in self._dstore.pending_operations("uninstall"):
            op_id = str(op.get("id") or "")
            try:
                payload = json.loads(str(op.get("payload_json") or "{}"))
            except ValueError:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            app_id = str(payload.get("app_id") or "")
            install_id = str(payload.get("install_id") or "")
            try:
                install = self._dstore.find_install(install_id) if install_id else None
                if install is None:
                    # 安装记录已删：只需清理可能残留的绑定并刷新配置。
                    leftover = (
                        self._dstore.bindings_for_install(install_id) if install_id else []
                    )
                    for binding in leftover:
                        self._dstore.delete_binding(str(binding["service_id"]))
                    if leftover:
                        self._reload_or_raise()
                    self._dstore.update_operation(op_id, "done", now=self._clock())
                    results.append({"id": op_id, "state": "done", "resumed": False})
                    continue
                outcome = self.uninstall(
                    app_id,
                    install_id,
                    stop_services=bool(payload.get("stop_services", True)),
                    remove_files=bool(payload.get("remove_files", True)),
                    remove_user_data=bool(payload.get("remove_user_data", False)),
                    _op_id=op_id,
                )
                results.append(
                    {
                        "id": op_id,
                        "state": "failed" if outcome.get("errors") else "done",
                        "resumed": True,
                        "errors": list(outcome.get("errors") or []),
                    }
                )
            except Exception as exc:  # noqa: BLE001 - 单条恢复失败不能拦住控制台启动
                try:
                    self._dstore.update_operation(
                        op_id, "failed", error=str(exc), now=self._clock()
                    )
                except Exception:  # noqa: BLE001
                    pass
                results.append(
                    {"id": op_id, "state": "failed", "resumed": True, "errors": [str(exc)]}
                )
        return results
