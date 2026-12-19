"""应用包 → 插件库的真实部署桥（计划 §5.1 / §5.5 / Task 7.2）。

为什么放在壳里而不是 `apphub-apps` 插件里：
- 插件库 `data/plugins/`、状态文件 `plugins-state.json`、操作日志 `plugin-ops.json`
  的唯一写者都是壳插件内核；应用插件只是「通知哪个应用安装完成了」；
- 应用安装事务与插件部署事务严格分离：应用文件已经落盘登记成功时，插件部署
  遇到任何问题都只记录在 `plugin_deploy` 结果里，绝不回滚用户下载的应用。

本桥实现 `plugin_sdk.ports.PluginPackageBridge`，由 `PluginRuntime` 注册为
`"apphub.plugin-packages"` 服务供 `apphub-apps` 动态取用。
"""

from __future__ import annotations

import copy
import json
import logging
import threading
from pathlib import Path
from typing import Any, Callable

from apphub.adapters.outbound.pluginhost.package_installer import package_digest
from apphub.adapters.outbound.pluginhost.state_store import atomic_write_json
from apphub.application.pluginhost import model as M
from apphub.application.shared.errors import (
    CODE_APP_NOT_FOUND,
    CODE_PLUGIN_IN_USE,
    CODE_PLUGIN_PACKAGE,
    AppError,
)
from apphub.host.plugin_recovery import (
    begin_operation,
    finish_operation,
    update_operation,
)
from apphub.host.plugin_seed import OFFICIAL_PLUGIN_ID_SET
from apphub.plugin_sdk.bundle import BundlePluginSpec, detect_plugin_bundles

logger = logging.getLogger("apphub.pluginhost.packages")

_JUNK_NAMES = {".ds_store", "thumbs.db"}
_BAD_STATES = {"error", "failed", "incompatible", "blocked_missing_dep", "blocked_duplicate"}


def _count_package_files(package_dir: Path) -> int:
    root = Path(package_dir)
    count = 0
    if not root.is_dir():
        return 0
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if "__pycache__" in rel.parts or rel.suffix in (".pyc", ".pyo") or rel.name.lower() in _JUNK_NAMES:
            continue
        count += 1
    return count


class PluginPackageBridgeImpl:
    """`PluginPackageBridge` 的壳侧实现（每个 PluginRuntime 一个实例）。"""

    def __init__(self, runtime, install_lookup: Callable[[str], dict | None] | None = None) -> None:
        self._runtime = runtime
        self._install_lookup = install_lookup
        # 同一运行时的部署/版本切换/卸载必须串行：避免自动部署与手动启停同时改同一份状态。
        self._lock = threading.RLock()
        self._status_path = Path(runtime.data_root) / "plugin-deploy-status.json"
        self._status: dict[str, dict] = {}
        self._install_rows: dict[str, dict] = {}
        self._load_status()

    # ------------------------------------------------------------------ 状态与查询
    def _load_status(self) -> None:
        path = self._status_path
        if not path.is_file():
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.warning("插件部署状态文件损坏，按空处理：%s", path)
            return
        if isinstance(raw, dict):
            self._status = {str(k): v for k, v in raw.items() if isinstance(v, dict)}

    def _save_status_locked(self) -> None:
        try:
            atomic_write_json(self._status_path, self._status)
        except OSError:
            logger.warning("写入插件部署状态文件失败：%s", self._status_path, exc_info=True)

    def _remember(self, install_id: str, result: dict, install_row: dict | None = None) -> dict:
        """按 install_id 记录最近一次部署结果（内存 + 原子写盘），供前端/能力重试查询。"""
        payload = copy.deepcopy(result)
        key = str(install_id or "")
        if key:
            with self._lock:
                self._status[key] = payload
                if install_row:
                    self._install_rows[key] = dict(install_row)
                self._save_status_locked()
        return payload

    def result_for_install(self, install_id: str) -> dict | None:
        key = str(install_id or "")
        if not key:
            return None
        with self._lock:
            if key not in self._status:
                # 可能在另一个时刻写了盘（例如重启后由新实例读取），补读一次。
                self._load_status()
            result = self._status.get(key)
            return copy.deepcopy(result) if isinstance(result, dict) else None

    def set_install_lookup(self, fn: Callable[[str], dict | None] | None) -> None:
        """由 `apphub-apps` 在 register 时注入安装记录查询函数（读自己的 installs 表）。"""
        if fn is not None and not callable(fn):
            return
        self._install_lookup = fn

    def _lookup_install(self, install_id: str, app_id: str = "") -> dict | None:
        ident = str(install_id or "")
        if not ident:
            return None
        if callable(self._install_lookup):
            try:
                row = self._install_lookup(ident)
            except Exception:  # noqa: BLE001 - 插件数据库不可用时退回快照
                row = None
            if isinstance(row, dict):
                if not app_id or str(row.get("app_id") or "") == str(app_id):
                    return row
        snapshot = self._install_rows.get(ident)
        if isinstance(snapshot, dict):
            if not app_id or str(snapshot.get("app_id") or "") == str(app_id):
                return snapshot
        return None

    def _settings_values(self) -> dict:
        try:
            values = self._runtime.settings_hub.get_values("apphub-apps")
        except Exception:  # noqa: BLE001 - 设置读取失败按默认值处理
            return {}
        return values if isinstance(values, dict) else {}

    @staticmethod
    def _result(
        install_id: str,
        app_id: str,
        state: str,
        plugins: list[dict],
        message: str = "",
        code: int = 0,
    ) -> dict:
        retryable = any(isinstance(item, dict) and item.get("retryable") for item in plugins)
        if state in ("failed", "partial"):
            retryable = True
        return {
            "install_id": str(install_id or ""),
            "app_id": str(app_id or ""),
            "state": state,
            "code": int(code or 0),
            "message": str(message or ""),
            "plugins": plugins,
            "retryable": bool(retryable),
        }

    @staticmethod
    def _overall_state(plugins: list[dict]) -> str:
        states = [str(item.get("state") or "") for item in plugins]
        bad = [state for state in states if state in _BAD_STATES]
        pending = any(state == "pending_consent" for state in states)
        if bad:
            return "failed" if len(bad) == len(states) else "partial"
        if pending:
            return "pending_consent"
        return "ok"

    # ------------------------------------------------------------------ 只读检测
    def inspect_install(self, install_row: dict) -> dict:
        """只读检测安装目录内的插件声明（不落盘、不执行）；目录不存在返回空列表。"""
        raw_path = str((install_row or {}).get("install_path") or "").strip() if isinstance(install_row, dict) else ""
        if not raw_path:
            return {"source": "none", "plugins": []}
        root = Path(raw_path)
        if not root.is_dir():
            return {"source": "none", "plugins": []}
        try:
            info = detect_plugin_bundles(root)
        except AppError:
            raise
        except Exception as exc:  # noqa: BLE001 - 非法声明统一按 6033 上抛
            raise AppError(CODE_PLUGIN_PACKAGE, f"识别包内插件失败：{exc}", field="plugins") from exc
        return {
            "source": str(info.get("source") or "none"),
            "plugins": [spec.to_dict() for spec in (info.get("plugins") or [])],
        }

    # ------------------------------------------------------------------ 部署
    @staticmethod
    def _option_flag(options: dict | None, keys: tuple[str, ...], default: bool) -> bool:
        if isinstance(options, dict):
            for key in keys:
                if key in options and options[key] is not None:
                    return bool(options[key])
        return bool(default)

    def deploy_from_install(self, install_row: dict, options: dict | None = None) -> dict:
        """把应用包内声明的插件复制到插件库并启用/激活（幂等）。"""
        with self._lock:
            row = dict(install_row or {})
            install_id = str(row.get("id") or "")
            app_id = str(row.get("app_id") or "")
            settings = self._settings_values()
            deploy = self._option_flag(
                options, ("deploy", "auto_deploy"), bool(settings.get("auto_deploy_plugins", True))
            )
            if not deploy:
                result = self._result(
                    install_id, app_id, "skipped", [], "已关闭自动部署插件（auto_deploy_plugins=false）"
                )
                return self._remember(install_id, result, row)
            enable = self._option_flag(
                options, ("enable", "auto_enable"), bool(settings.get("auto_enable_plugins", True))
            )

            raw_path = str(row.get("install_path") or "").strip()
            specs: list[BundlePluginSpec] = []
            if raw_path and Path(raw_path).is_dir():
                try:
                    detected = detect_plugin_bundles(Path(raw_path))
                    specs = list(detected.get("plugins") or [])
                except AppError as exc:
                    result = self._result(
                        install_id,
                        app_id,
                        "failed",
                        [],
                        f"应用包内插件声明非法：{exc.message}",
                        exc.code,
                    )
                    return self._remember(install_id, result, row)
            if not specs:
                result = self._result(
                    install_id, app_id, "none", [], "包内未声明 apphub 插件"
                )
                return self._remember(install_id, result, row)

            plugins_out: list[dict] = []
            for spec in specs:
                plugins_out.append(self._deploy_one(spec, install_id, enable))
            overall = self._overall_state(plugins_out)
            message = self._summary_message(overall, plugins_out)
            result = self._result(install_id, app_id, overall, plugins_out, message)
            return self._remember(install_id, result, row)

    @staticmethod
    def _summary_message(overall: str, plugins: list[dict]) -> str:
        total = len(plugins)
        active = sum(1 for item in plugins if item.get("state") == "active")
        pending = sum(1 for item in plugins if item.get("state") == "pending_consent")
        failed = sum(1 for item in plugins if item.get("state") in _BAD_STATES)
        if overall == "ok":
            return f"已部署 {total} 个插件（激活 {active} 个）"
        if overall == "pending_consent":
            return f"已部署 {total} 个插件，其中 {pending} 个需要确认后再启用"
        if overall == "partial":
            return f"部分插件处理失败：成功 {total - failed} 个，失败 {failed} 个"
        return f"插件部署失败（{failed}/{total}）"

    # ------------------------------------------------------------------ 单个插件部署
    def _write_state_entry(
        self,
        plugin_id: str,
        *,
        enabled: bool,
        origin: str,
        install_id: str,
        add_ref: bool = True,
    ) -> dict:
        """更新 `plugins-state.json`：保留 pinned/consent_digest，按需追加 install_ref。"""
        snapshot: dict = {}

        def mut(state: dict) -> None:
            entry = state["plugins"].get(plugin_id)
            if not isinstance(entry, dict):
                entry = {
                    "enabled": False,
                    "consent_digest": None,
                    "pinned": False,
                    "origin": origin,
                    "install_refs": [],
                }
                state["plugins"][plugin_id] = entry
            refs = [str(item) for item in (entry.get("install_refs") or [])]
            if add_ref and install_id and install_id not in refs:
                refs.append(install_id)
            entry["enabled"] = bool(enabled)
            entry["origin"] = str(origin or entry.get("origin") or "app")
            entry["install_refs"] = refs
            entry.setdefault("pinned", False)
            entry.setdefault("consent_digest", None)
            snapshot.clear()
            snapshot.update(dict(entry))

        self._runtime.state_store.update(mut)
        return snapshot

    def _state_entry(self, plugin_id: str) -> dict:
        state = self._runtime.state_store.get()
        entry = (state.get("plugins") or {}).get(plugin_id)
        return dict(entry) if isinstance(entry, dict) else {}

    def _deploy_one(self, spec: BundlePluginSpec, install_id: str, enable: bool) -> dict:
        runtime = self._runtime
        pid = spec.id
        desired_enabled = bool(enable and spec.auto_enable)
        out: dict[str, Any] = {
            "id": pid,
            "version": spec.version,
            "dir_name": spec.dir_name,
            "name": spec.manifest.name,
            "activation": spec.manifest.activation,
            "auto_enable": bool(spec.auto_enable),
            "depends_on_app": bool(spec.depends_on_app),
            "via": spec.via,
            "state": "error",
            "retryable": True,
        }
        op = begin_operation(
            runtime.ops_path,
            op="install",
            stage="staged",
            plugin_id=pid,
            dir_name=spec.dir_name,
            origin="app",
            install_id=install_id,
        )
        op_id = op["op_id"]
        stage = "staged"
        try:
            # ① 复制为独立副本到 data/plugins/<id>@<ver>/（同一摘要幂等）
            installed = runtime.installer.install_from_dir(spec.source_dir)
            stage = "copied"
            update_operation(
                runtime.ops_path,
                op_id,
                stage="copied",
                plugin_id=pid,
                dir_name=installed.dir_name,
                plugin_dir=str(installed.path),
                version=installed.version,
                install_id=install_id,
            )
            # ② 期望态：origin=app、install_refs 追加 install_id、enabled 按策略计算
            self._write_state_entry(
                pid,
                enabled=desired_enabled,
                origin="app",
                install_id=install_id,
                add_ref=True,
            )
            stage = "registered"
            update_operation(runtime.ops_path, op_id, stage="registered")
            # ③ 扫描让运行态感知新目录/新状态
            runtime.scan_and_plan()
            view = runtime.get_plugin(pid)
            status = str(view.get("status") or "")
            out["version"] = str(view.get("version") or spec.version)
            out["dir_name"] = str(view.get("dirName") or spec.dir_name)

            # ④ 第三方插件未确认：留在 pending_consent，不执行 Python
            if status == M.STATE_PENDING_CONSENT:
                out.update(
                    {
                        "state": "pending_consent",
                        "consent": view.get("consent"),
                        "message": "第三方插件需要用户确认包摘要后才能启用",
                        "retryable": False,
                    }
                )
            elif status == M.STATE_DISABLED:
                out.update({"state": "disabled", "message": "插件已部署但未启用", "retryable": False})
            elif status == M.STATE_INACTIVE:
                if view.get("activation") == "startup":
                    # ⑤ 仅 startup 插件部署后立即激活；on-demand 必须等首次请求才 register
                    try:
                        runtime.activate(pid)
                    except AppError as exc:
                        fresh = runtime.get_plugin(pid)
                        err = fresh.get("error") or {}
                        out.update(
                            {
                                "state": str(fresh.get("status") or "error"),
                                "code": int(err.get("code") or exc.code),
                                "message": str(err.get("message") or exc.message),
                                "retryable": not bool(err.get("locked")),
                            }
                        )
                    else:
                        fresh = runtime.get_plugin(pid)
                        out.update(
                            {
                                "state": str(fresh.get("status") or "active"),
                                "message": "插件已部署并激活",
                                "retryable": False,
                            }
                        )
                else:
                    out.update(
                        {
                            "state": "inactive",
                            "message": "按需激活插件已部署启用，首次请求时加载",
                            "retryable": False,
                        }
                    )
            elif status == M.STATE_ACTIVE:
                out.update({"state": "active", "message": "插件已激活", "retryable": False})
            elif status == M.STATE_ERROR:
                err = view.get("error") or {}
                out.update(
                    {
                        "state": "error",
                        "code": int(err.get("code") or 0),
                        "message": str(err.get("message") or "插件处于错误状态"),
                        "retryable": not bool(err.get("locked")),
                    }
                )
            elif status in (M.STATE_INCOMPATIBLE, M.STATE_BLOCKED_MISSING_DEP, M.STATE_BLOCKED_DUPLICATE):
                out.update(
                    {
                        "state": status,
                        "message": str(view.get("error") or "") or f"插件当前状态：{status}",
                        "retryable": False,
                    }
                )
            else:
                # safe_mode_skipped 等：如实报告，不冒充成功
                out.update(
                    {
                        "state": status or "error",
                        "message": f"插件当前状态：{status or 'unknown'}",
                        "retryable": False,
                    }
                )
            update_operation(runtime.ops_path, op_id, stage="done")
            finish_operation(runtime.ops_path, op_id)
            return out
        except AppError as exc:
            try:
                if stage == "staged":
                    finish_operation(runtime.ops_path, op_id)
                else:
                    update_operation(runtime.ops_path, op_id, last_error=exc.message)
            except Exception:  # noqa: BLE001
                pass
            out.update(
                {
                    "state": "error",
                    "code": int(exc.code),
                    "message": str(exc.message),
                    "retryable": True,
                }
            )
            return out
        except Exception as exc:  # noqa: BLE001 - 单个插件失败不能拖垮其它插件
            logger.warning("部署插件 %s 失败", pid, exc_info=True)
            try:
                if stage == "staged":
                    finish_operation(runtime.ops_path, op_id)
                else:
                    update_operation(runtime.ops_path, op_id, last_error=str(exc))
            except Exception:  # noqa: BLE001
                pass
            out.update(
                {
                    "state": "error",
                    "code": CODE_PLUGIN_PACKAGE,
                    "message": f"部署插件失败：{exc}",
                    "retryable": True,
                }
            )
            return out

    # ------------------------------------------------------------------ 重试
    def retry_deploy(self, install_id: str, install_row: dict | None = None) -> dict:
        """按 install_id 重新部署（从 apps DB 查询安装记录，缺省退回上次快照）。"""
        ident = str(install_id or "")
        row = dict(install_row) if isinstance(install_row, dict) else self._lookup_install(ident)
        if row is None:
            result = self._result(
                ident,
                "",
                "failed",
                [],
                f"找不到安装记录：{ident}",
                CODE_APP_NOT_FOUND,
            )
            result["retryable"] = False
            return self._remember(ident, result)
        # 用户显式点重试：忽略 auto_deploy_plugins=false，但仍遵循自动启用策略
        return self.deploy_from_install(row, {"deploy": True})

    # ------------------------------------------------------------------ 版本切换
    def _consent_need(self, pid: str, spec: BundlePluginSpec, existing: dict) -> tuple[bool, str]:
        """判断新版本是否需要重新确认摘要（与 runtime 的免确认规则保持一致）。"""
        if pid in OFFICIAL_PLUGIN_ID_SET:
            return False, ""
        if str(existing.get("origin") or "").lower() == "seed":
            return False, ""
        try:
            digest = package_digest(spec.source_dir)
        except OSError:
            digest = ""
        return True, digest

    def _consent_info_for(self, spec: BundlePluginSpec, digest: str, source: str) -> dict:
        permissions = [
            {"id": perm, "label": M.PERMISSION_LABELS.get(perm, perm)}
            for perm in spec.manifest.permissions
        ]
        return {
            "digest": digest,
            "digestShort": digest[:12],
            "id": spec.id,
            "version": spec.version,
            "permissions": permissions,
            "file_count": _count_package_files(spec.source_dir),
            "has_python": bool(spec.manifest.python_entry),
            "source": source,
            "unverified": spec.id not in OFFICIAL_PLUGIN_ID_SET,
        }

    def on_version_activated(self, app_id: str, install_id: str) -> dict | None:
        """应用切换 active 版本时，把关联插件切换到新版本（失败回滚旧版）。"""
        with self._lock:
            row = self._lookup_install(install_id, app_id)
            if row is None:
                return None
            raw_path = str(row.get("install_path") or "").strip()
            if not raw_path or not Path(raw_path).is_dir():
                return None
            try:
                detected = detect_plugin_bundles(Path(raw_path))
                specs = list(detected.get("plugins") or [])
            except AppError as exc:
                result = self._result(
                    install_id,
                    app_id,
                    "failed",
                    [],
                    f"应用包内插件声明非法：{exc.message}",
                    exc.code,
                )
                return self._remember(install_id, result, row)
            if not specs:
                return self._remember(
                    install_id,
                    self._result(install_id, app_id, "none", [], "包内未声明 apphub 插件"),
                    row,
                )
            settings = self._settings_values()
            default_enable = bool(settings.get("auto_enable_plugins", True))
            plugins_out: list[dict] = []
            for spec in specs:
                plugins_out.append(self._activate_version_one(spec, install_id, default_enable))
            overall = self._overall_state(plugins_out)
            result = self._result(
                install_id,
                app_id,
                overall,
                plugins_out,
                self._summary_message(overall, plugins_out),
            )
            return self._remember(install_id, result, row)

    def _activate_version_one(
        self, spec: BundlePluginSpec, install_id: str, default_enable: bool
    ) -> dict:
        runtime = self._runtime
        pid = spec.id
        existing = self._state_entry(pid)
        rec = runtime._records.get(pid)
        versions = runtime._installed_versions().get(pid, [])
        same_dir_installed = spec.version in versions and (runtime.plugins_dir / spec.dir_name).is_dir()

        # 从未安装过：等同首次部署
        if rec is None and not versions:
            return self._deploy_one(spec, install_id, default_enable)

        # 已安装同版本目录：只补引用，必要时重新激活（幂等）
        if same_dir_installed and (rec is None or rec.manifest.version == spec.version):
            if existing:
                # 用户显式禁用过的插件不因“切到另一个引用同版本的应用”被悄悄重新启用
                desired_enabled = bool(existing.get("enabled", False))
            else:
                desired_enabled = bool(default_enable and spec.auto_enable)
            self._write_state_entry(
                pid,
                enabled=desired_enabled,
                origin=str(existing.get("origin") or "app"),
                install_id=install_id,
                add_ref=True,
            )
            runtime.scan_and_plan()
            view = runtime.get_plugin(pid)
            if view.get("status") == M.STATE_INACTIVE and view.get("activation") == "startup":
                try:
                    runtime.activate(pid)
                except AppError:
                    pass
                view = runtime.get_plugin(pid)
            return self._outcome_for_view(spec, view)

        # 新版本尚未落位时，先核对 consent（需要确认则不动旧版）
        needs, digest = self._consent_need(pid, spec, existing)
        if needs and digest and (existing.get("consent_digest") or "") != digest:
            return {
                "id": pid,
                "version": spec.version,
                "dir_name": spec.dir_name,
                "state": "pending_consent",
                "consent": self._consent_info_for(spec, digest, install_id),
                "message": "新版本插件需要确认包摘要，旧版本保持不变",
                "retryable": False,
            }

        old_manifest = rec.manifest if rec is not None else None
        old_dir_name = rec.dir_name if rec is not None else ""
        old_package_dir = rec.package_dir if rec is not None else None
        old_was_active = bool(rec is not None and rec.status in (M.STATE_ACTIVE, M.STATE_ACTIVATING))
        old_enabled = bool(rec.enabled) if rec is not None else bool(existing.get("enabled", False))
        if existing or rec is not None:
            desired_enabled = old_enabled
        else:
            desired_enabled = bool(default_enable and spec.auto_enable)
        pinned = bool(existing.get("pinned", False))

        # 1) 停旧版（有租约 / 被依赖 → 6034，记失败原因且不动任何文件）
        if old_was_active or (rec is not None and rec.enabled):
            try:
                runtime.disable(pid)
            except AppError as exc:
                return {
                    "id": pid,
                    "version": spec.version,
                    "dir_name": spec.dir_name,
                    "state": "error",
                    "code": int(exc.code),
                    "message": str(exc.message),
                    "retryable": int(exc.code) == CODE_PLUGIN_IN_USE,
                }

        op = begin_operation(
            runtime.ops_path,
            op="install",
            stage="staged",
            plugin_id=pid,
            dir_name=spec.dir_name,
            origin=str(existing.get("origin") or "app"),
            install_id=install_id,
        )
        op_id = op["op_id"]
        new_installed = False
        try:
            installed = runtime.installer.install_from_dir(spec.source_dir)
            new_installed = True
            update_operation(
                runtime.ops_path,
                op_id,
                stage="copied",
                plugin_id=pid,
                dir_name=installed.dir_name,
                plugin_dir=str(installed.path),
                version=installed.version,
                install_id=install_id,
            )
            # 状态同插件 id 共用 enabled 字段：保留 pinned/consent/origin，只追加引用并恢复启用
            self._write_state_entry(
                pid,
                enabled=desired_enabled,
                origin=str(existing.get("origin") or "app"),
                install_id=install_id,
                add_ref=True,
            )
            update_operation(runtime.ops_path, op_id, stage="registered")
            runtime.reload(pid)
            view = runtime.get_plugin(pid)
            # 降级场景：旧的高版本目录仍在时扫描会优先选高版本；移走不需要的高版本。
            if str(view.get("version") or "") != spec.version and not pinned:
                self._trash_other_versions(pid, keep_dir=installed.dir_name)
                runtime.reload(pid)
                view = runtime.get_plugin(pid)
            if desired_enabled and view.get("status") == M.STATE_INACTIVE and view.get("activation") == "startup":
                try:
                    runtime.activate(pid)
                except AppError:
                    pass
                view = runtime.get_plugin(pid)
            outcome = self._outcome_for_view(spec, view)
            if outcome.get("state") in _BAD_STATES:
                raise AppError(
                    int(outcome.get("code") or 0) or CODE_PLUGIN_PACKAGE,
                    str(outcome.get("message") or "新版本插件激活失败"),
                )
            update_operation(runtime.ops_path, op_id, stage="done")
            finish_operation(runtime.ops_path, op_id)
            return outcome
        except Exception as exc:  # noqa: BLE001 - 失败必须回滚旧版
            logger.warning("插件 %s 版本切换到 %s 失败，尝试回滚旧版", pid, spec.version, exc_info=True)
            code = exc.code if isinstance(exc, AppError) else CODE_PLUGIN_PACKAGE
            message = exc.message if isinstance(exc, AppError) else str(exc)
            try:
                update_operation(runtime.ops_path, op_id, last_error=message)
                finish_operation(runtime.ops_path, op_id)
            except Exception:  # noqa: BLE001
                pass
            # 移走未成功的新版目录，避免下次扫描又把坏版本选回来
            if new_installed and (runtime.plugins_dir / spec.dir_name).exists() and spec.dir_name != old_dir_name:
                try:
                    runtime.installer.move_to_trash(spec.dir_name)
                except Exception:  # noqa: BLE001
                    pass
            rollback_ok = self._rollback_old(pid, old_manifest, old_package_dir, old_dir_name, old_was_active, old_enabled)
            suffix = "（已回滚到旧版本）" if rollback_ok else "（回滚旧版本失败）"
            return {
                "id": pid,
                "version": spec.version,
                "dir_name": spec.dir_name,
                "state": "error",
                "code": int(code),
                "message": f"{message}{suffix}",
                "retryable": True,
            }

    def _rollback_old(
        self,
        pid: str,
        old_manifest,
        old_package_dir,
        old_dir_name: str,
        old_was_active: bool,
        old_enabled: bool,
    ) -> bool:
        runtime = self._runtime
        if old_manifest is None or old_package_dir is None or not Path(old_package_dir).is_dir():
            return False
        try:
            self._write_state_entry(
                pid,
                enabled=bool(old_enabled),
                origin=self._state_entry(pid).get("origin") or "app",
                install_id="",
                add_ref=False,
            )
            runtime.scan_and_plan()
            # 旧目录可能不是最高版本：直接让 runtime 用已知旧目录恢复
            if old_was_active:
                runtime._rollback_to(pid, old_manifest, Path(old_package_dir), old_dir_name)
            return True
        except Exception:  # noqa: BLE001
            logger.warning("回滚插件 %s 旧版本失败", pid, exc_info=True)
            return False

    def _trash_other_versions(self, plugin_id: str, *, keep_dir: str) -> list[str]:
        runtime = self._runtime
        removed: list[str] = []
        if not runtime.plugins_dir.is_dir():
            return removed
        for entry in list(runtime.plugins_dir.iterdir()):
            if not entry.is_dir() or entry.name.startswith(".") or entry.name == keep_dir:
                continue
            if not entry.name.startswith(f"{plugin_id}@"):
                continue
            try:
                runtime.installer.move_to_trash(entry.name)
                removed.append(entry.name)
            except Exception:  # noqa: BLE001
                logger.warning("移走插件旧版本目录失败：%s", entry.name, exc_info=True)
        return removed

    def _outcome_for_view(self, spec: BundlePluginSpec, view: dict) -> dict:
        status = str(view.get("status") or "error")
        out: dict[str, Any] = {
            "id": spec.id,
            "version": str(view.get("version") or spec.version),
            "dir_name": str(view.get("dirName") or spec.dir_name),
            "state": status,
            "retryable": False,
        }
        if status == M.STATE_PENDING_CONSENT:
            out["consent"] = view.get("consent")
            out["message"] = "第三方插件需要用户确认包摘要后才能启用"
        elif status == M.STATE_ERROR:
            err = view.get("error") or {}
            out["code"] = int(err.get("code") or 0)
            out["message"] = str(err.get("message") or "插件激活失败")
            out["retryable"] = not bool(err.get("locked"))
        elif status == M.STATE_INACTIVE:
            out["message"] = "按需激活插件已启用，首次请求时加载"
        elif status in (M.STATE_INCOMPATIBLE, M.STATE_BLOCKED_MISSING_DEP, M.STATE_BLOCKED_DUPLICATE):
            out["message"] = f"插件当前状态：{status}"
        elif status == M.STATE_ACTIVE:
            out["message"] = "插件已激活"
        else:
            out["message"] = f"插件当前状态：{status}"
        return out

    # ------------------------------------------------------------------ 卸载联动
    def on_install_uninstalled(self, app_id: str, install_id: str) -> dict:
        """解除 install_id 的引用；origin=app 且无引用且未 pinned 的插件停用并移 `.trash`。"""
        with self._lock:
            runtime = self._runtime
            ident = str(install_id or "")
            summary: dict[str, Any] = {
                "app_id": str(app_id or ""),
                "install_id": ident,
                "refs_updated": [],
                "uninstalled": [],
                "kept": [],
                "failed": [],
            }
            state = runtime.state_store.get()
            plugins_state = state.get("plugins") or {}
            targets = [
                pid
                for pid, entry in plugins_state.items()
                if isinstance(entry, dict) and ident in [str(item) for item in (entry.get("install_refs") or [])]
            ]
            if not targets:
                return summary

            # 1) 先统一移除该 install_id 的引用并落盘
            def mut(working: dict) -> None:
                for pid in targets:
                    entry = working["plugins"].get(pid)
                    if not isinstance(entry, dict):
                        continue
                    refs = [str(item) for item in (entry.get("install_refs") or []) if str(item) != ident]
                    entry["install_refs"] = refs

            runtime.state_store.update(mut)
            refreshed = runtime.state_store.get().get("plugins") or {}

            for pid in targets:
                entry = refreshed.get(pid) or {}
                refs = [str(item) for item in (entry.get("install_refs") or [])]
                origin = str(entry.get("origin") or "manual")
                pinned = bool(entry.get("pinned", False))
                summary["refs_updated"].append(pid)
                # origin=manual 或 pinned 只解除引用，不卸载目录
                if refs or pinned or origin != "app":
                    if pinned:
                        summary["kept"].append({"id": pid, "reason": "pinned", "code": 0})
                    continue
                if pid not in runtime._records and not runtime.has_package(pid):
                    # 插件目录已不存在：清理残留状态条目
                    def pop_entry(working: dict, target: str = pid) -> None:
                        working["plugins"].pop(target, None)

                    runtime.state_store.update(pop_entry)
                    summary["uninstalled"].append({"id": pid, "trash_path": None})
                    continue
                try:
                    outcome = runtime.uninstall(pid, purge_data=False)
                except AppError as exc:
                    if exc.code == CODE_PLUGIN_IN_USE:
                        # 有活跃租约/被依赖：保留目录与状态，交回用户/稍后处理
                        summary["kept"].append({"id": pid, "reason": exc.message, "code": exc.code})
                    else:
                        summary["failed"].append({"id": pid, "code": exc.code, "message": exc.message})
                    continue
                except Exception as exc:  # noqa: BLE001 - 单个插件失败不阻断其它插件
                    logger.warning("卸载插件 %s 失败", pid, exc_info=True)
                    summary["failed"].append({"id": pid, "code": CODE_PLUGIN_PACKAGE, "message": str(exc)})
                    continue
                if outcome.get("kept") or outcome.get("pinned"):
                    summary["kept"].append({"id": pid, "reason": "pinned", "code": 0})
                    continue
                # runtime.uninstall 只移走当前选中版本的目录；同 id 的旧版本目录一并清理
                leftovers = self._trash_other_versions(pid, keep_dir="")
                if leftovers:
                    def pop_left(working: dict, target: str = pid) -> None:
                        working["plugins"].pop(target, None)

                    runtime.state_store.update(pop_left)
                    runtime.scan_and_plan()
                summary["uninstalled"].append(
                    {"id": pid, "trash_path": outcome.get("trash_path"), "extra_trashed": leftovers}
                )
            if summary["uninstalled"]:
                runtime.scan_and_plan()
            return summary


__all__ = ["PluginPackageBridgeImpl"]
