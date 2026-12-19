"""插件宿主运行时编排层（计划 P1 Task 1.5 / 契约 §2、§3）。

职责一句话：把「磁盘上的插件包 + `plugins-state.json` 里的期望态」编排成
「可被壳 HTTP / 槽位路由 / MCP 消费的运行态」，并保证插件代码只在受控时机执行。

关键不变量：
- 每次激活使用全新 `PluginContext` / `PluginActivation`；超时或停用先 `activation.valid=False`
  再 `OwnerRegistry.dispose_owner` 强制回收，迟到写永远进不了注册表；
- `register(ctx)` 在独立 daemon 线程执行，5s 预算；超时锁定（`error.locked=True`），
  后续激活一律 6029 且不再起第二个线程，只有显式 disable（或重启进程）解除；
- 启动阶段回调由 `run_startup_phases()` 统一按 `recover → reconcile → daemon` 执行；
  热装/热启的插件若阶段已跑过，会立刻补跑它自己的三阶段回调；
- 非官方且非 seed 来源的插件，激活前必须 `consent_digest == package_digest(目录)`，
  否则停在 `pending_consent` 并输出供用户确认的展示数据；
- `list_plugins_payload()` 是前端唯一消费口，字段形状严格按契约 §3。
"""

from __future__ import annotations

import copy
import logging
import shutil
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from apphub.adapters.outbound.credentials import Credentials
from apphub.adapters.outbound.pluginhost.module_loader import ModuleLoader
from apphub.adapters.outbound.pluginhost.package_installer import PackageInstaller, package_digest
from apphub.adapters.outbound.pluginhost.state_store import PluginsStateStore
from apphub.application.pluginhost import model as M
from apphub.application.pluginhost.capabilities import CapabilityRegistry
from apphub.application.pluginhost.context import PluginActivation, PluginContext
from apphub.application.pluginhost.event_bus import EventBus
from apphub.application.pluginhost.loader_plan import LoadPlan, build_plan
from apphub.application.pluginhost.manifest import is_valid_fqn, load_manifest_file
from apphub.application.pluginhost.registry import OwnerRegistry, RouteRegistry, ServiceRegistry
from apphub.application.pluginhost.settings_hub import SettingsHub
from apphub.application.pluginhost.slots import SlotRegistry
from apphub.application.shared.errors import (
    CODE_BAD_REQUEST,
    CODE_PLUGIN_ACTIVATE,
    CODE_PLUGIN_API_VERSION,
    CODE_PLUGIN_CONSENT_REQUIRED,
    CODE_PLUGIN_CONFLICT,
    CODE_PLUGIN_NOT_FOUND,
    CODE_PLUGIN_STATE,
    AppError,
)
from apphub.env_compat import get_env
from apphub.host.plugin_recovery import (
    begin_operation,
    finish_operation,
    recover_plugin_operations,
    update_operation,
)
from apphub.host.plugin_seed import (
    OFFICIAL_PLUGIN_ID_SET,
    OFFICIAL_PLUGIN_IDS,
    available_official_packages,
    normalize_profile,
    seed_for_profile,
)
from apphub.host.settings import resolve_home
from apphub.plugin_sdk.ports import (
    SERVICE_EVENT_LOG,
    SERVICE_PLUGIN_PACKAGES,
    PluginPackageBridge,
)

logger = logging.getLogger("apphub.pluginhost.runtime")

# 官方插件在壳静态槽位表中的专属 API 前缀（与 adapters/inbound/pluginhost/route_slots.py 共用同一张表）。
# PluginContext.register_router 只允许 `/api/ext/<pluginId>` 与本表内属于本插件的前缀。
OFFICIAL_PREFIXES: dict[str, tuple[str, ...]] = {
    "apphub-services": (
        "/api/services",
        "/api/ports",
        "/api/groups",
        "/api/tick",
        "/api/config",
        "/api/admin/services",
        "/api/legends",
    ),
    "apphub-resource": ("/api/resource",),
    "apphub-notes": ("/api/notes",),
    "apphub-apps": ("/api/apps", "/api/repositories", "/api/transfers", "/api/publishing"),
}

# 默认单次激活的 register 预算与阶段回调预算（秒）。
DEFAULT_REGISTER_TIMEOUT_S = 5.0
DEFAULT_PHASE_TIMEOUT_S = 10.0

_JUNK_NAMES = {".ds_store", "thumbs.db"}


def _count_package_files(package_dir: Path) -> int:
    """统计包内有效文件数（与 package_digest 同口径排除缓存垃圾）。"""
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


def _safe_default_repo_root(config_dir: Path) -> Path:
    """由 `<home>/config` 推导运行的默认项目根；不再假设固定四层仓库结构。"""
    config_root = Path(config_dir).resolve()
    if config_root.name == "config":
        return config_root.parent
    return resolve_home()


def build_host_paths(
    host_paths: dict[str, str] | None = None,
    *,
    config_dir: str | Path | None = None,
    data_root: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> dict[str, str]:
    """规范化 `{config_dir, data_root, repo_root, plugins_dir}` 四个绝对路径。

    优先级：显式 `host_paths` 里的键 > 单参数 `config_dir/data_root/repo_root` > 默认 apphub 根推导。
    """
    base = dict(host_paths or {})
    home = resolve_home()
    config = Path(base.get("config_dir") or config_dir or (home / "config")).resolve()
    data = Path(base.get("data_root") or data_root or (home / "data")).resolve()
    raw_repo = base.get("repo_root") or repo_root
    repo = Path(raw_repo).resolve() if raw_repo else _safe_default_repo_root(config)
    raw_plugins = base.get("plugins_dir")
    plugins = Path(raw_plugins).resolve() if raw_plugins else (data / "plugins")
    return {
        "config_dir": str(config),
        "data_root": str(data),
        "repo_root": str(repo),
        "plugins_dir": str(plugins),
    }


@dataclass
class _PluginRecord:
    """单个插件在运行时的全部状态（运行态 + 期望态缓存 + 激活句柄）。"""

    plugin_id: str
    manifest: M.PluginManifest
    package_dir: Path
    dir_name: str
    status: str = M.STATE_DISABLED
    error: dict | None = None
    enabled: bool = False
    origin: str = "manual"
    pinned: bool = False
    consent_digest: str | None = None
    install_refs: list[str] = field(default_factory=list)
    plan_status: str | None = None
    plan_diagnostics: list[dict] = field(default_factory=list)
    runtime_diagnostics: list[dict] = field(default_factory=list)
    activation_obj: PluginActivation | None = None
    activation_lock: threading.RLock = field(default_factory=threading.RLock)
    pending_consent_digest: str | None = None


class PluginRuntime:
    """插件运行时编排入口（同时作为 `PluginContext.host` 注入）。"""

    def __init__(
        self,
        *,
        host_paths: dict[str, str] | None = None,
        config_dir: str | Path | None = None,
        data_root: str | Path | None = None,
        repo_root: str | Path | None = None,
        profile: str | None = None,
        safe_mode: bool = False,
        packages_dir: Path | None = None,
        plugin_data_root: Path | None = None,
        credentials=None,
        platform_facade=None,
        state_store=None,
        settings_hub=None,
        installer=None,
        registry=None,
        event_bus=None,
        loader=None,
        seed_packages: bool | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self.host_paths = build_host_paths(
            host_paths, config_dir=config_dir, data_root=data_root, repo_root=repo_root
        )
        self.config_dir = Path(self.host_paths["config_dir"])
        self.data_root = Path(self.host_paths["data_root"])
        self.repo_root = Path(self.host_paths["repo_root"])
        self.plugins_dir = Path(self.host_paths["plugins_dir"])
        # 数据/配置目录上的额外产品路径
        self.packages_dir = (
            Path(packages_dir).resolve() if packages_dir is not None else (self.config_dir.parent / "packages")
        )
        self.plugin_data_root = (
            Path(plugin_data_root).resolve() if plugin_data_root is not None else (self.data_root / "plugin-data")
        )
        self._ops_path = self.data_root / "plugin-ops.json"

        # 四个注册表 + 事件总线；若外部直接注入 owner registry，就沿用它的子注册表，避免两套账
        self.routes = RouteRegistry()
        self.services = ServiceRegistry()
        self.capabilities = CapabilityRegistry()
        self.slots = SlotRegistry()
        if registry is not None:
            self.registry = registry
            self.routes = getattr(registry, "routes", self.routes)
            self.services = getattr(registry, "services", self.services)
            self.capabilities = getattr(registry, "capabilities", self.capabilities)
            self.slots = getattr(registry, "slots", self.slots)
            if event_bus is None:
                event_bus = getattr(registry, "event_bus", None)
        if event_bus is None:
            event_bus = EventBus(provider_resolver=lambda: self.services.get(SERVICE_EVENT_LOG))
        else:
            try:
                event_bus.set_provider_resolver(lambda: self.services.get(SERVICE_EVENT_LOG))
            except Exception:  # noqa: BLE001 - 外部注入的 EventBus 可能没有该 setter
                pass
        self.event_bus = event_bus
        if registry is None:
            # 官方插件默认优先级 10，第三方默认 0（ServiceRegistry 未显式指定时取 0）
            self.registry = OwnerRegistry(
                routes=self.routes,
                services=self.services,
                capabilities=self.capabilities,
                slots=self.slots,
                event_bus=self.event_bus,
                owner_priorities={plugin_id: 10 for plugin_id in OFFICIAL_PLUGIN_IDS},
            )

        self.state_store = state_store or PluginsStateStore(self.data_root / "plugins-state.json")
        self._credentials = credentials or Credentials(self.config_dir / "credentials.json")
        self.settings_hub = settings_hub or SettingsHub(self.plugin_data_root, self._credentials)
        self.installer = installer or PackageInstaller(self.plugins_dir)
        self.loader = loader or ModuleLoader()
        self.platform_facade = platform_facade

        self.revision = 0
        self.register_timeout_s = DEFAULT_REGISTER_TIMEOUT_S
        self.phase_timeout_s = DEFAULT_PHASE_TIMEOUT_S
        self._seed_packages = seed_packages
        self._profile_override = profile
        # 安全模式：构造参数为 True，或环境变量 APPHUB_SAFE_MODE=1 等真值（与 Settings.from_env 同口径）
        env_safe = str(get_env("SAFE_MODE", "")).strip().lower() in ("1", "true", "yes", "on")
        self.is_safe_mode = bool(safe_mode) or env_safe

        self._records: dict[str, _PluginRecord] = {}
        self._order: list[str] = []
        self._active_order: list[str] = []
        self._plan = LoadPlan()
        self._scan_diagnostics: list[dict] = []
        self._ran_phases: set[str] = set()
        self._phase_done: dict[str, set[str]] = {phase: set() for phase in M.PHASES}
        self.profile = "bare"
        # 壳内核提供的插件包部署桥始终存在（契约 §4.4 / P7 真实实现）。
        # import 放在函数内避免 `plugin_packages` 反向引用 runtime 造成导入环。
        from apphub.host.plugin_packages import PluginPackageBridgeImpl

        self._package_bridge = PluginPackageBridgeImpl(self)
        try:
            self.services.register(SERVICE_PLUGIN_PACKAGES, self._package_bridge, "shell", priority=10)
        except AppError:
            # 外部注入的 ServiceRegistry 已注册过同名服务时不重复登记
            pass

        self._resolve_profile()
        # 初始化就写入一次 preferred_providers（服务解析在插件 register 期间就要生效）
        try:
            state = self.state_store.get()
            self.services.set_preferred(state.get("preferred_providers") or {})
        except Exception:  # noqa: BLE001
            logger.warning("初始化 preferred_providers 失败", exc_info=True)

    # ------------------------------------------------------------------ 基础工具
    def _bump(self) -> None:
        self.revision += 1

    @property
    def ops_path(self) -> Path:
        return self._ops_path

    def official_prefixes(self, plugin_id: str) -> tuple[str, ...]:
        """`PluginContext` 需要的官方槽前缀白名单。"""
        return OFFICIAL_PREFIXES.get(plugin_id, ())

    def _require(self, plugin_id: str) -> _PluginRecord:
        rec = self._records.get(plugin_id)
        if rec is None:
            raise AppError(CODE_PLUGIN_NOT_FOUND, f"插件不存在或未安装：{plugin_id}", field="plugin_id")
        return rec

    def _resolve_profile(self) -> str:
        """profile 优先级：构造参数 > APPHUB_PROFILE > state.profile > 全新默认 bare。"""
        explicit = str(self._profile_override or "").strip().lower()
        env_val = str(get_env("PROFILE", "") or "").strip().lower()
        state_val = ""
        try:
            state_val = str((self.state_store.get() or {}).get("profile") or "").strip().lower()
        except Exception:  # noqa: BLE001
            state_val = ""
        raw = explicit or env_val or state_val or "bare"
        self.profile = normalize_profile(raw, default="bare")
        return self.profile

    def _consent_requirement(self, rec: _PluginRecord) -> tuple[bool, str]:
        """是否需要 consent 以及当前包摘要。

        规则（契约 §2）：
        - 六个官方 id 视作可信官方，不强制 consent；
        - `origin == "seed"` 的随包插件视作可信 seed，不强制 consent；
        - 其余（手动安装 / 应用部署的第三方包）必须 `consent_digest == 当前目录摘要`。
        """
        if rec.plugin_id in OFFICIAL_PLUGIN_ID_SET:
            return False, ""
        if str(rec.origin or "").lower() == "seed":
            return False, ""
        try:
            digest = package_digest(rec.package_dir)
        except OSError:
            digest = ""
        return True, digest

    def _update_plugin_state(self, plugin_id: str, **fields) -> None:
        """原子更新 `plugins-state.json` 中单个插件的期望态字段。"""

        def mut(state: dict) -> None:
            entry = state["plugins"].get(plugin_id)
            if entry is None:
                entry = {
                    "enabled": False,
                    "consent_digest": None,
                    "pinned": False,
                    "origin": "manual",
                    "install_refs": [],
                }
                state["plugins"][plugin_id] = entry
            for key, value in fields.items():
                if key in ("enabled", "pinned"):
                    entry[key] = bool(value)
                elif key == "install_refs":
                    entry[key] = [str(item) for item in (value or [])]
                elif key == "consent_digest":
                    entry[key] = value if value else None
                elif key == "origin":
                    entry[key] = str(value or "manual")
                else:
                    entry[key] = value

        self.state_store.update(mut)

    # ------------------------------------------------------------------ 扫描与状态求值
    def _scan_and_plan_raw(self) -> dict:
        """扫描 `data/plugins/*/manifest.json` → 选择版本/依赖拓扑 → 同步内存记录。"""
        state = self.state_store.get()
        candidates: list[M.PluginManifest] = []
        scan_diags: list[dict] = []
        if self.plugins_dir.is_dir():
            for entry in sorted(self.plugins_dir.iterdir()):
                if not entry.is_dir() or entry.name.startswith("."):
                    continue
                if not (entry / "manifest.json").is_file():
                    continue
                try:
                    manifest = load_manifest_file(
                        entry / "manifest.json", dir_name=entry.name, check_entry_files=True
                    )
                except AppError as exc:
                    scan_diags.append({"dir": entry.name, "code": exc.code, "message": exc.message})
                    continue
                candidates.append(manifest)
        plan, order = build_plan(candidates)
        self._scan_diagnostics = scan_diags
        self._plan = plan
        selected = plan.selected
        # 把 manifest.settingsTabs[0].schema 登记进 SettingsHub（读取默认值/HTTP 保存校验都靠它）
        for pid, manifest in selected.items():
            tabs = manifest.settings_tabs
            if tabs and isinstance(tabs[0].schema, dict):
                try:
                    self.settings_hub.register_schema(pid, tabs[0].schema)
                except Exception:  # noqa: BLE001 - schema 非法不阻断扫描，由保存时校验兜底
                    logger.warning("插件 %s 的 settings schema 登记失败", pid, exc_info=True)

        for pid, manifest in selected.items():
            entry = (state.get("plugins") or {}).get(pid) or {}
            enabled = bool(entry.get("enabled", False))
            origin = str(entry.get("origin") or "manual")
            pinned = bool(entry.get("pinned", False))
            consent = entry.get("consent_digest") or None
            refs = [str(item) for item in (entry.get("install_refs") or [])]
            rec = self._records.get(pid)
            if rec is not None and rec.status in (M.STATE_ACTIVE, M.STATE_ACTIVATING):
                # 已激活实例仍跑旧目录：版本切换只能走 reload（先停旧再切新），
                # 避免一次普通扫描把正在服务的插件悄悄换掉。
                rec.enabled = enabled
                rec.origin = origin
                rec.pinned = pinned
                rec.consent_digest = consent
                rec.install_refs = refs
                if rec.package_dir == manifest.package_dir:
                    rec.manifest = manifest
                    rec.dir_name = manifest.dir_name
                rec.plan_status = plan.statuses.get(pid)
                rec.plan_diagnostics = list(plan.diagnostics.get(pid, []))
                continue
            if rec is None:
                rec = _PluginRecord(
                    plugin_id=pid,
                    manifest=manifest,
                    package_dir=manifest.package_dir,
                    dir_name=manifest.dir_name,
                )
                self._records[pid] = rec
            else:
                rec.manifest = manifest
                rec.package_dir = manifest.package_dir
                rec.dir_name = manifest.dir_name
                # 非激活态重扫：旧激活句柄已不存在；保留 locked error（重启或显式 disable 才解除）
                if not (rec.error and rec.error.get("locked")):
                    rec.error = None
                rec.activation_obj = None
            rec.enabled = enabled
            rec.origin = origin
            rec.pinned = pinned
            rec.consent_digest = consent
            rec.install_refs = refs
            rec.plan_status = plan.statuses.get(pid)
            rec.plan_diagnostics = list(plan.diagnostics.get(pid, []))

        # 目录被删除的插件：若是激活态则先停掉再移除记录
        for pid in list(self._records):
            if pid in selected:
                continue
            rec = self._records.pop(pid)
            if rec.activation_obj is not None or rec.status in (M.STATE_ACTIVE, M.STATE_ACTIVATING):
                try:
                    self._stop_record(rec, unload=True)
                except Exception:  # noqa: BLE001
                    logger.warning("清理已消失插件 %s 失败", pid, exc_info=True)
            if pid in self._active_order:
                self._active_order.remove(pid)

        # 顺序：拓扑序（依赖先激活）在前，被阻断/不兼容的插件按 id 字典序附后
        self._order = [pid for pid in order if pid in self._records]
        ordered_set = set(self._order)
        self._order += sorted(pid for pid in self._records if pid not in ordered_set)
        self._recompute_statuses()
        self._bump()
        return {
            "order": list(self._order),
            "statuses": self.statuses(),
            "selected": sorted(selected),
            "diagnostics": [dict(item) for item in scan_diags],
        }

    def _compute_status(self, rec: _PluginRecord) -> str:
        """按契约 §4.3 的优先级计算非激活态运行状态。"""
        if not rec.enabled:
            if not (rec.error and rec.error.get("locked")):
                rec.error = None
            return M.STATE_DISABLED
        if rec.error and rec.error.get("locked"):
            return M.STATE_ERROR
        if self.is_safe_mode:
            # 计划 §4.3 启动步骤 6：安全模式下 enabled=false→disabled、
            # consent 缺失/不符→pending_consent，其余非壳插件一律 safe_mode_skipped。
            needs, digest = self._consent_requirement(rec)
            if needs and rec.consent_digest != digest:
                rec.pending_consent_digest = digest
                rec.error = None
                return M.STATE_PENDING_CONSENT
            rec.pending_consent_digest = None
            rec.error = None
            return M.STATE_SAFE_MODE_SKIPPED
        if rec.plan_status == M.STATE_INCOMPATIBLE:
            rec.error = None
            return M.STATE_INCOMPATIBLE
        if rec.plan_status == M.STATE_BLOCKED_MISSING_DEP:
            rec.error = None
            return M.STATE_BLOCKED_MISSING_DEP
        if rec.plan_status == M.STATE_BLOCKED_DUPLICATE:
            rec.error = None
            return M.STATE_BLOCKED_DUPLICATE
        if rec.plan_status == M.STATE_ERROR:
            diag = next(
                (item for item in rec.plan_diagnostics if int(item.get("code", 0)) == CODE_PLUGIN_CONFLICT),
                None,
            ) or (rec.plan_diagnostics[0] if rec.plan_diagnostics else {})
            rec.error = {
                "code": int(diag.get("code", CODE_PLUGIN_CONFLICT)),
                "message": str(diag.get("message") or "插件依赖存在环"),
                "phase": "plan",
                "locked": False,
            }
            return M.STATE_ERROR
        needs, digest = self._consent_requirement(rec)
        if needs and rec.consent_digest != digest:
            rec.pending_consent_digest = digest
            rec.error = None
            return M.STATE_PENDING_CONSENT
        rec.pending_consent_digest = None
        rec.error = None
        # 可运行但尚未激活：startup 插件稍后由 start() 激活；on-demand 保持 inactive
        return M.STATE_INACTIVE

    def _recompute_statuses(self) -> None:
        for pid in self._order:
            rec = self._records.get(pid)
            if rec is None:
                continue
            if rec.status in (M.STATE_ACTIVE, M.STATE_ACTIVATING):
                continue
            if rec.error and rec.error.get("locked"):
                rec.status = M.STATE_ERROR
                continue
            rec.status = self._compute_status(rec)

    # ------------------------------------------------------------------ 对外查询
    def scan_and_plan(self) -> dict:
        with self._lock:
            info = self._scan_and_plan_raw()
            return {"profile": self.profile, "safe_mode": self.is_safe_mode, **info}

    def statuses(self) -> dict[str, str]:
        return {pid: self._records[pid].status for pid in self._order if pid in self._records}

    def plugin_state(self, plugin_id: str) -> str:
        rec = self._records.get(plugin_id)
        return rec.status if rec is not None else ""

    def is_active(self, plugin_id: str) -> bool:
        rec = self._records.get(plugin_id)
        return rec is not None and rec.status == M.STATE_ACTIVE

    def has_package(self, plugin_id: str) -> bool:
        """判断 `data/plugins` 里是否有该 id 的任意版本目录（目录名 `<id>@<ver>` + manifest）。"""
        if not self.plugins_dir.is_dir():
            return False
        for entry in self.plugins_dir.iterdir():
            if not entry.is_dir() or entry.name.startswith(".") or "@" not in entry.name:
                continue
            if entry.name.split("@", 1)[0] != plugin_id:
                continue
            if (entry / "manifest.json").is_file():
                return True
        return False

    def _installed_versions(self) -> dict[str, list[str]]:
        result: dict[str, list[str]] = {}
        if not self.plugins_dir.is_dir():
            return result
        for entry in sorted(self.plugins_dir.iterdir()):
            if not entry.is_dir() or entry.name.startswith(".") or "@" not in entry.name:
                continue
            if not (entry / "manifest.json").is_file():
                continue
            plugin_id, version = entry.name.split("@", 1)
            result.setdefault(plugin_id, []).append(version)
        return result

    # ------------------------------------------------------------------ 状态机动作
    def _enabled_dependents(self, plugin_id: str) -> list[str]:
        """仍有已启用插件硬依赖 `plugin_id` 时，禁止停用/卸载/热重载（6034）。"""
        dependents: list[str] = []
        for pid, rec in self._records.items():
            if pid == plugin_id or not rec.enabled:
                continue
            if plugin_id in rec.manifest.plugin_requires():
                dependents.append(pid)
        return sorted(dependents)

    def _stop_record(self, rec: _PluginRecord, *, unload: bool = True) -> None:
        """停止一个插件的 Python 实例：失效 ctx → dispose → 强制清注册项 → 清模块缓存。"""
        activation = rec.activation_obj
        if activation is not None:
            # 先失效上下文，挡住任何迟到写；再 dispose 插件自己的清理回调
            activation.valid = False
        dispose = activation.dispose if activation is not None else None
        rec.activation_obj = None
        try:
            self.registry.dispose_owner(rec.plugin_id, plugin_dispose=dispose)
        except Exception:  # noqa: BLE001
            logger.warning("停止插件 %s 时清理注册项异常", rec.plugin_id, exc_info=True)
        if unload:
            try:
                self.loader.unload(rec.plugin_id)
            except Exception:  # noqa: BLE001
                logger.warning("卸载插件 %s 模块缓存异常", rec.plugin_id, exc_info=True)
        if rec.plugin_id in self._active_order:
            self._active_order.remove(rec.plugin_id)
        for done_set in self._phase_done.values():
            done_set.discard(rec.plugin_id)

    def _activate_record_locked(self, rec: _PluginRecord) -> dict:
        """在持有 `rec.activation_lock` 的前提下执行一次激活（本次激活独立 ctx + 5s 预算）。"""
        plugin_id = rec.plugin_id
        if rec.status == M.STATE_ACTIVE:
            return self._view_for(rec)
        if rec.error and rec.error.get("locked"):
            raise AppError(
                CODE_PLUGIN_STATE,
                f"插件 {plugin_id} 因 register 超时已锁定（6029），必须先禁用后重启或手工处理",
            )
        if not rec.enabled:
            raise AppError(CODE_PLUGIN_STATE, f"插件 {plugin_id} 未启用，不能激活（6029）")
        if rec.plan_status == M.STATE_INCOMPATIBLE:
            rec.status = M.STATE_INCOMPATIBLE
            rec.error = None
            self._bump()
            raise AppError(CODE_PLUGIN_API_VERSION, f"插件 {plugin_id} 与宿主 apiVersion 不兼容")
        if rec.plan_status == M.STATE_BLOCKED_MISSING_DEP:
            rec.status = M.STATE_BLOCKED_MISSING_DEP
            rec.error = None
            self._bump()
            raise AppError(CODE_PLUGIN_STATE, f"插件 {plugin_id} 缺少依赖，不能激活")
        if rec.plan_status == M.STATE_ERROR:
            rec.status = M.STATE_ERROR
            diag = next(
                (item for item in rec.plan_diagnostics if int(item.get("code", 0)) == CODE_PLUGIN_CONFLICT),
                None,
            ) or (rec.plan_diagnostics[0] if rec.plan_diagnostics else {})
            rec.error = {
                "code": int(diag.get("code", CODE_PLUGIN_CONFLICT)),
                "message": str(diag.get("message") or "插件依赖存在环"),
                "phase": "plan",
                "locked": False,
            }
            self._bump()
            raise AppError(CODE_PLUGIN_CONFLICT, rec.error["message"])

        # 激活前重新核对当前目录摘要：外部改了包文件必须退回待确认
        needs, digest = self._consent_requirement(rec)
        if needs and rec.consent_digest != digest:
            rec.pending_consent_digest = digest
            rec.status = M.STATE_PENDING_CONSENT
            rec.error = None
            self._bump()
            raise AppError(
                CODE_PLUGIN_CONSENT_REQUIRED,
                f"插件 {plugin_id} 需要确认当前包内容摘要后才可激活",
                field="consent",
            )
        if self.is_safe_mode:
            rec.status = M.STATE_SAFE_MODE_SKIPPED
            rec.error = None
            self._bump()
            raise AppError(CODE_PLUGIN_STATE, f"安全模式下插件 {plugin_id} 不执行 Python")

        if rec.manifest.python_entry:
            rec.status = M.STATE_ACTIVATING
            rec.error = None
            self._bump()
            activation = PluginActivation(plugin_id)
            ctx = PluginContext(plugin_id=plugin_id, activation=activation, host=self)
            activation.ctx = ctx
            rec.activation_obj = activation
            try:
                module = self.loader.load(plugin_id, rec.package_dir, rec.manifest.python_entry)
            except AppError as exc:
                rec.activation_obj = None
                rec.status = M.STATE_ERROR
                rec.error = {
                    "code": exc.code,
                    "message": exc.message,
                    "phase": "register",
                    "locked": False,
                }
                try:
                    self.loader.unload(plugin_id)
                except Exception:  # noqa: BLE001
                    pass
                self._bump()
                raise
            except Exception as exc:  # noqa: BLE001
                rec.activation_obj = None
                rec.status = M.STATE_ERROR
                rec.error = {
                    "code": CODE_PLUGIN_ACTIVATE,
                    "message": f"加载插件入口失败：{exc}",
                    "phase": "register",
                    "locked": False,
                }
                try:
                    self.loader.unload(plugin_id)
                except Exception:  # noqa: BLE001
                    pass
                self._bump()
                raise AppError(CODE_PLUGIN_ACTIVATE, rec.error["message"]) from exc

            register_fn = getattr(module, "register", None)
            if not callable(register_fn):
                rec.activation_obj = None
                rec.status = M.STATE_ERROR
                rec.error = {
                    "code": CODE_PLUGIN_ACTIVATE,
                    "message": "插件 Python 入口缺少 register(ctx) 函数",
                    "phase": "register",
                    "locked": False,
                }
                try:
                    self.loader.unload(plugin_id)
                except Exception:  # noqa: BLE001
                    pass
                self._bump()
                raise AppError(CODE_PLUGIN_ACTIVATE, rec.error["message"])

            result_box: dict[str, Any] = {}
            error_box: dict[str, BaseException] = {}

            def _run_register() -> None:
                try:
                    result_box["value"] = register_fn(ctx)
                except BaseException as exc:  # noqa: BLE001 - 原样回传给激活线程
                    error_box["error"] = exc

            worker = threading.Thread(target=_run_register, name=f"plugin-register-{plugin_id}", daemon=True)
            worker.start()
            worker.join(timeout=float(self.register_timeout_s))
            if worker.is_alive():
                # 超时：先置 valid=False 让迟到写立即 6029，再强制清空本 owner 全部注册项
                activation.valid = False
                try:
                    self.registry.dispose_owner(plugin_id)
                except Exception:  # noqa: BLE001
                    logger.warning("超时清理插件 %s 注册项失败", plugin_id, exc_info=True)
                try:
                    self.loader.unload(plugin_id)
                except Exception:  # noqa: BLE001
                    pass
                if rec.activation_obj is activation:
                    rec.activation_obj = None
                rec.status = M.STATE_ERROR
                rec.error = {
                    "code": CODE_PLUGIN_ACTIVATE,
                    "message": (
                        f"插件 {plugin_id} register(ctx) 超时（{self.register_timeout_s:.0f}s），"
                        "已锁定；请禁用该插件或使用安全模式重启"
                    ),
                    "phase": "register",
                    "locked": True,
                }
                self._bump()
                raise AppError(CODE_PLUGIN_ACTIVATE, rec.error["message"])
            if "error" in error_box:
                activation.valid = False
                try:
                    self.registry.dispose_owner(plugin_id)
                except Exception:  # noqa: BLE001
                    logger.warning("回滚插件 %s 注册项失败", plugin_id, exc_info=True)
                try:
                    self.loader.unload(plugin_id)
                except Exception:  # noqa: BLE001
                    pass
                if rec.activation_obj is activation:
                    rec.activation_obj = None
                exc = error_box["error"]
                if isinstance(exc, AppError):
                    code, message = exc.code, exc.message
                else:
                    code, message = CODE_PLUGIN_ACTIVATE, f"插件 {plugin_id} register(ctx) 失败：{exc}"
                rec.status = M.STATE_ERROR
                rec.error = {"code": code, "message": message, "phase": "register", "locked": False}
                self._bump()
                raise AppError(code, message) from exc
            dispose = result_box.get("value")
            activation.dispose = dispose if callable(dispose) else None
            rec.activation_obj = activation
        else:
            # 纯 web 插件：无 Python 入口，启用即可被前端加载
            rec.activation_obj = None

        # 登记 manifest 声明的槽位贡献（冲突由 SlotRegistry 拒载并留诊断，不拖垮插件）
        for contribution in rec.manifest.slots:
            try:
                self.registry.apply_slot(plugin_id, contribution)
            except Exception:  # noqa: BLE001
                logger.warning("插件 %s 槽位登记异常", plugin_id, exc_info=True)

        rec.status = M.STATE_ACTIVE
        rec.error = None
        if plugin_id not in self._active_order:
            self._active_order.append(plugin_id)
        self._bump()
        # 热装/热启：若启动阶段已经跑过，则立刻补跑本插件的三阶段回调
        self._run_phases_for_owner_after_activation(plugin_id)
        return self._view_for(rec)

    def activate(self, plugin_id: str) -> dict:
        """显式激活（启动候选或 on-demand 触发）；register 预算 5s，超时锁定。"""
        rec = self._require(plugin_id)
        with rec.activation_lock:
            return self._activate_record_locked(rec)

    def invoke_capability(
        self,
        fqn: str,
        args: dict | None = None,
        confirm: bool = False,
    ) -> Any:
        """统一能力调用入口（HTTP / MCP / Web ctx 共用）。

        与 `capabilities.invoke` 的差别：FQN 属主是已启用的 `on-demand` 插件且尚未激活时，
        先按契约「首次能力调用触发惰性激活」并发安全地 `ensure_active(owner)`，再执行 handler。
        导航 `visibleWhen` 求值不走这里（直接读注册表），避免渲染导航时执行插件 Python。
        """
        if not isinstance(fqn, str) or not is_valid_fqn(fqn.strip()):
            raise AppError(
                CODE_BAD_REQUEST,
                f"能力 FQN 不合法（应为 apphub:<pluginId>:<object>.<action>）：{fqn!r}",
                field="fqn",
            )
        normalized = fqn.strip()
        owner = normalized.split(":", 2)[1]
        rec = self._records.get(owner)
        if rec is not None and rec.enabled:
            if rec.error and rec.error.get("locked"):
                raise AppError(
                    CODE_PLUGIN_STATE,
                    f"插件 {owner} 因 register 超时已锁定（6029），后续请求不再重试",
                )
            # 并发首请求：第一个请求把状态置为 activating，其余请求必须进锁等待激活完成，
            # 不能把 activating 当成「未启用」直接回 6025。
            if rec.status in (M.STATE_INACTIVE, M.STATE_ACTIVATING):
                self.ensure_active(owner)
        return self.capabilities.invoke(normalized, args, confirm)

    def ensure_active(self, plugin_id: str) -> dict:
        """on-demand 惰性激活；并发调用由 per-plugin 锁串行，只 register 一次。"""
        rec = self._require(plugin_id)
        with rec.activation_lock:
            if rec.status == M.STATE_ACTIVE:
                return self._view_for(rec)
            if rec.error and rec.error.get("locked"):
                raise AppError(
                    CODE_PLUGIN_STATE,
                    f"插件 {plugin_id} 因 register 超时已锁定（6029），后续请求不再重试",
                )
            if not rec.enabled:
                raise AppError(CODE_PLUGIN_STATE, f"插件 {plugin_id} 未启用")
            if rec.status == M.STATE_PENDING_CONSENT:
                raise AppError(
                    CODE_PLUGIN_CONSENT_REQUIRED,
                    f"插件 {plugin_id} 需要先确认当前包内容摘要",
                    field="consent",
                )
            if rec.status in (
                M.STATE_INCOMPATIBLE,
                M.STATE_BLOCKED_MISSING_DEP,
                M.STATE_BLOCKED_DUPLICATE,
                M.STATE_SAFE_MODE_SKIPPED,
            ):
                raise AppError(CODE_PLUGIN_STATE, f"插件 {plugin_id} 当前状态为 {rec.status}，不能激活")
            return self._activate_record_locked(rec)

    def enable(self, plugin_id: str) -> dict:
        rec = self._require(plugin_id)
        with rec.activation_lock:
            if rec.error and rec.error.get("locked"):
                raise AppError(
                    CODE_PLUGIN_STATE,
                    f"插件 {plugin_id} 因超时已锁定（6029），必须先禁用再重新启用",
                )
            self._update_plugin_state(plugin_id, enabled=True)
            rec.enabled = True
            if rec.status not in (M.STATE_ACTIVE, M.STATE_ACTIVATING):
                if rec.error and not rec.error.get("locked"):
                    rec.error = None
                rec.status = self._compute_status(rec)
            self._bump()
            if rec.status == M.STATE_INACTIVE and rec.manifest.activation == "startup":
                return self._activate_record_locked(rec)
            return self._view_for(rec)

    def disable(self, plugin_id: str) -> dict:
        rec = self._require(plugin_id)
        dependents = self._enabled_dependents(plugin_id)
        with rec.activation_lock:
            # 活跃租约 / 被已启用插件依赖 → 6034（在停止任何东西之前检查）
            self.registry.assert_not_in_use(plugin_id, dependents=dependents)
            self._stop_record(rec, unload=True)
            self._update_plugin_state(plugin_id, enabled=False)
            rec.enabled = False
            rec.error = None
            rec.pending_consent_digest = None
            rec.status = M.STATE_DISABLED
            self._bump()
            return self._view_for(rec)

    def reload(self, plugin_id: str) -> dict:
        """热重载：清旧实例与 `sys.modules` → 重扫选新版本 → 失败回滚旧版。"""
        rec = self._require(plugin_id)
        with rec.activation_lock:
            if rec.error and rec.error.get("locked"):
                raise AppError(CODE_PLUGIN_STATE, f"插件 {plugin_id} 因超时已锁定（6029），必须先禁用")
            dependents = self._enabled_dependents(plugin_id)
            self.registry.assert_not_in_use(plugin_id, dependents=dependents)
            was_active = rec.status == M.STATE_ACTIVE
            was_enabled = rec.enabled
            old_manifest = rec.manifest
            old_package_dir = rec.package_dir
            old_dir_name = rec.dir_name
            # 先停旧实例并清 sys.modules（避免同包名 import 命中旧缓存）
            self._stop_record(rec, unload=True)
            rec.status = M.STATE_INACTIVE if was_enabled else M.STATE_DISABLED
            rec.error = None
            self._scan_and_plan_raw()
            new_rec = self._records.get(plugin_id)
            if new_rec is None:
                # 插件目录消失：按不存在处理
                raise AppError(CODE_PLUGIN_NOT_FOUND, f"插件目录已不存在：{plugin_id}", field="plugin_id")
            new_rec.status = self._compute_status(new_rec)
            self._bump()
            if not was_active:
                return self._view_for(new_rec)
            if new_rec.status != M.STATE_INACTIVE:
                # 新版需要同意 / 不兼容 / 缺依赖 / 安全模式跳过：不擅自激活
                return self._view_for(new_rec)
            try:
                return self._activate_record_locked(new_rec)
            except AppError as exc:
                rollback_ok = self._rollback_to(plugin_id, old_manifest, old_package_dir, old_dir_name)
                suffix = (
                    f"（已回滚到旧版本 {old_manifest.version}）"
                    if rollback_ok
                    else "（回滚旧版本失败：rollback failed）"
                )
                raise AppError(exc.code, f"{exc.message}{suffix}", field=exc.field) from exc

    def _rollback_to(
        self,
        plugin_id: str,
        manifest: M.PluginManifest,
        package_dir: Path,
        dir_name: str,
    ) -> bool:
        """新版 register 失败后，从仍保留在 `data/plugins` 的旧目录恢复激活。"""
        if not (Path(package_dir) / "manifest.json").is_file():
            return False
        rec = self._records.get(plugin_id)
        if rec is None:
            rec = _PluginRecord(
                plugin_id=plugin_id,
                manifest=manifest,
                package_dir=Path(package_dir),
                dir_name=dir_name,
                enabled=True,
            )
            self._records[plugin_id] = rec
            if plugin_id not in self._order:
                self._order.append(plugin_id)
        self._stop_record(rec, unload=True)
        rec.manifest = manifest
        rec.package_dir = Path(package_dir)
        rec.dir_name = dir_name
        rec.plan_status = None
        rec.plan_diagnostics = []
        rec.error = None
        rec.status = M.STATE_INACTIVE
        self._bump()
        try:
            self._activate_record_locked(rec)
            return True
        except AppError:
            return False

    def uninstall(self, plugin_id: str, *, purge_data: bool = False) -> dict:
        rec = self._require(plugin_id)
        dependents = self._enabled_dependents(plugin_id)
        op = begin_operation(
            self._ops_path,
            op="uninstall",
            stage="disposing",
            plugin_id=plugin_id,
            dir_name=rec.dir_name,
            plugin_dir=str(rec.package_dir),
            origin=rec.origin,
        )
        op_id = op["op_id"]
        try:
            with rec.activation_lock:
                self.registry.assert_not_in_use(plugin_id, dependents=dependents)
                self._stop_record(rec, unload=True)
                self._update_plugin_state(plugin_id, enabled=False)
                rec.enabled = False
                update_operation(self._ops_path, op_id, stage="disabled")
                if rec.pinned:
                    # pinned 插件被应用/用户固定引用：只停用并保留目录，不自动移 .trash
                    rec.status = M.STATE_DISABLED
                    rec.error = None
                    self._bump()
                    finish_operation(self._ops_path, op_id)
                    return {
                        "id": plugin_id,
                        "uninstalled": False,
                        "kept": True,
                        "pinned": True,
                        "trash_path": None,
                        "purge_data": bool(purge_data),
                    }
                trash_path = None
                if (self.plugins_dir / rec.dir_name).exists():
                    moved = self.installer.move_to_trash(rec.dir_name)
                    trash_path = str(moved)
                update_operation(self._ops_path, op_id, stage="moved_to_trash", trash_path=trash_path)
                # 移除期望态记录（其它版本存在时保留 disabled 由扫描重新判定）
                if not self._has_other_installed_version(plugin_id, exclude=rec.dir_name):
                    def mut(state: dict) -> None:
                        state["plugins"].pop(plugin_id, None)

                    self.state_store.update(mut)
                self._records.pop(plugin_id, None)
                if plugin_id in self._active_order:
                    self._active_order.remove(plugin_id)
                if plugin_id in self._order:
                    self._order.remove(plugin_id)
                if purge_data:
                    target = self._data_dir_for(plugin_id)
                    if target.exists():
                        shutil.rmtree(target, ignore_errors=True)
                finish_operation(self._ops_path, op_id)
                # 重扫让依赖方进入 blocked_missing_dep，并刷新顺序/revision
                self._scan_and_plan_raw()
                self._bump()
                return {
                    "id": plugin_id,
                    "uninstalled": True,
                    "kept": False,
                    "pinned": False,
                    "trash_path": trash_path,
                    "purge_data": bool(purge_data),
                }
        except Exception as exc:  # noqa: BLE001
            try:
                update_operation(self._ops_path, op_id, last_error=str(exc))
                finish_operation(self._ops_path, op_id)
            except Exception:  # noqa: BLE001
                pass
            raise

    def _has_other_installed_version(self, plugin_id: str, *, exclude: str = "") -> bool:
        if not self.plugins_dir.is_dir():
            return False
        for entry in self.plugins_dir.iterdir():
            if not entry.is_dir() or entry.name == exclude or entry.name.startswith("."):
                continue
            if entry.name.startswith(f"{plugin_id}@") and (entry / "manifest.json").is_file():
                return True
        return False

    def _data_dir_for(self, plugin_id: str) -> Path:
        root = getattr(self.settings_hub, "_root", None)
        if root is not None:
            return Path(root) / plugin_id
        return self.plugin_data_root / plugin_id

    def set_consent(self, plugin_id: str, digest: str, confirm: bool) -> dict:
        rec = self._require(plugin_id)
        if confirm is not True:
            raise AppError(CODE_BAD_REQUEST, "确认插件权限与摘要必须显式 confirm=true", field="confirm")
        if rec.error and rec.error.get("locked"):
            raise AppError(CODE_PLUGIN_STATE, f"插件 {plugin_id} 已锁定，不能通过确认摘要解锁")
        with rec.activation_lock:
            needs, current = self._consent_requirement(rec)
            if not needs:
                return self._view_for(rec)
            if str(digest) != current:
                raise AppError(
                    CODE_PLUGIN_CONSENT_REQUIRED,
                    "确认的摘要与当前插件目录不一致（包内容可能已变化），请重新确认",
                    field="digest",
                )
            self._update_plugin_state(plugin_id, consent_digest=current)
            rec.consent_digest = current
            rec.pending_consent_digest = None
            if rec.status not in (M.STATE_ACTIVE, M.STATE_ACTIVATING):
                rec.status = self._compute_status(rec)
            self._bump()
            if rec.enabled and rec.status == M.STATE_INACTIVE and rec.manifest.activation == "startup":
                return self._activate_record_locked(rec)
            return self._view_for(rec)

    def install_package(
        self,
        *,
        zip_path=None,
        dir_path=None,
        enable: bool = True,
        auto_enable: bool = True,
        origin: str = "manual",
    ) -> dict:
        if (zip_path is None) == (dir_path is None):
            raise AppError(CODE_BAD_REQUEST, "安装插件必须且只能提供 zip_path 或 dir_path 之一")
        effective_enable = bool(enable) and bool(auto_enable)
        op = begin_operation(self._ops_path, op="install", stage="staged", origin=origin)
        op_id = op["op_id"]
        stage = "staged"
        try:
            if zip_path is not None:
                installed = self.installer.install_from_zip(Path(zip_path))
            else:
                installed = self.installer.install_from_dir(Path(dir_path))
            stage = "copied"
            update_operation(
                self._ops_path,
                op_id,
                stage="copied",
                plugin_id=installed.plugin_id,
                dir_name=installed.dir_name,
                plugin_dir=str(installed.path),
                version=installed.version,
            )
            state = self.state_store.get()
            existed = installed.plugin_id in (state.get("plugins") or {})
            if not existed:
                self._update_plugin_state(
                    installed.plugin_id,
                    enabled=effective_enable,
                    origin=origin,
                    consent_digest=None,
                    pinned=False,
                    install_refs=[],
                )
            else:
                self._update_plugin_state(
                    installed.plugin_id,
                    enabled=effective_enable,
                    origin=origin,
                )
            stage = "registered"
            update_operation(self._ops_path, op_id, stage="registered")
            self._scan_and_plan_raw()
            rec = self._records.get(installed.plugin_id)
            if rec is not None:
                # 已激活的旧版本继续跑旧目录（版本切换走 reload），不在这里改动它的运行态
                if rec.status not in (M.STATE_ACTIVE, M.STATE_ACTIVATING):
                    rec.status = self._compute_status(rec)
                    self._bump()
                    if rec.enabled and rec.status == M.STATE_INACTIVE and rec.manifest.activation == "startup":
                        try:
                            with rec.activation_lock:
                                self._activate_record_locked(rec)
                        except AppError as exc:
                            # 安装事务本身已成功；激活失败保留在运行态错误里，供前端展示重试
                            logger.warning("插件 %s 安装后激活失败：%s", installed.plugin_id, exc.message)
            update_operation(self._ops_path, op_id, stage="done")
            finish_operation(self._ops_path, op_id)
            if rec is not None:
                return self._view_for(rec)
            return {"id": installed.plugin_id, "dirName": installed.dir_name}
        except Exception as exc:  # noqa: BLE001
            try:
                if stage == "staged":
                    # 复制前的失败没有留下半成品，直接清掉事务记录
                    finish_operation(self._ops_path, op_id)
                else:
                    # 复制之后失败保留记录，启动恢复会按阶段补登记/移 .trash
                    update_operation(self._ops_path, op_id, last_error=str(exc))
            except Exception:  # noqa: BLE001
                pass
            raise

    def set_state_plugin_fields(self, plugin_id: str, **fields) -> dict:
        rec = self._require(plugin_id)
        allowed = {"enabled", "consent_digest", "pinned", "origin", "install_refs"}
        unknown = set(fields) - allowed
        if unknown:
            raise AppError(CODE_BAD_REQUEST, f"不支持的插件状态字段：{sorted(unknown)}")
        self._update_plugin_state(plugin_id, **fields)
        if "pinned" in fields:
            rec.pinned = bool(fields["pinned"])
        if "origin" in fields:
            rec.origin = str(fields["origin"] or "manual")
        if "install_refs" in fields:
            rec.install_refs = [str(item) for item in (fields["install_refs"] or [])]
        if "consent_digest" in fields:
            rec.consent_digest = fields["consent_digest"] or None
        if "enabled" in fields:
            rec.enabled = bool(fields["enabled"])
            if rec.status not in (M.STATE_ACTIVE, M.STATE_ACTIVATING) and not (
                rec.error and rec.error.get("locked")
            ):
                rec.status = self._compute_status(rec)
        self._bump()
        return self._view_for(rec)

    def set_preferred_providers(self, mapping: dict) -> dict:
        if not isinstance(mapping, dict):
            raise AppError(CODE_BAD_REQUEST, "preferred_providers 必须是对象")
        normalized = {
            str(key): str(value)
            for key, value in mapping.items()
            if isinstance(key, str) and isinstance(value, str) and value
        }

        def mut(state: dict) -> None:
            state["preferred_providers"] = normalized

        self.state_store.update(mut)
        self.services.set_preferred(normalized)
        self.event_bus.publish(
            kind="provider.changed",
            text="插件主用提供方配置已切换",
            source="shell",
            data={"preferred_providers": normalized},
        )
        self._bump()
        return normalized

    def set_route_overrides(self, mapping: dict) -> dict:
        if not isinstance(mapping, dict):
            raise AppError(CODE_BAD_REQUEST, "route_overrides 必须是对象")
        normalized = {
            str(key): str(value)
            for key, value in mapping.items()
            if isinstance(key, str) and isinstance(value, str) and value
        }

        def mut(state: dict) -> None:
            state["route_overrides"] = normalized

        self.state_store.update(mut)
        self._bump()
        return normalized

    # ------------------------------------------------------------------ 生命周期
    def start(self) -> dict:
        """启动编排：scan → seed/profile → recover_ops → consent/安全模式 → 激活 startup 插件。"""
        with self._lock:
            self._resolve_profile()
            self._scan_and_plan_raw()

        seed_info = seed_for_profile(
            profile=self.profile,
            packages_dir=self.packages_dir,
            plugins_dir=self.plugins_dir,
            installer=self.installer,
            seed_enabled=self._seed_packages,
        )
        if seed_info.get("copied"):
            with self._lock:
                self._scan_and_plan_raw()

        recovery_info = recover_plugin_operations(
            self._ops_path, self.plugins_dir, self.state_store, self.installer
        )
        if recovery_info.get("registered") or recovery_info.get("trashed") or recovery_info.get("restored"):
            with self._lock:
                self._scan_and_plan_raw()

        with self._lock:
            changed = self._persist_profile_defaults()
            if changed:
                self._scan_and_plan_raw()
            state = self.state_store.get()
            self.services.set_preferred(state.get("preferred_providers") or {})
            self._recompute_statuses()
            # 旧键一次性迁移（§4.7 第 4 条）：首次激活前把 console-settings.json 的旧非默认键
            # 搬进对应插件的 settings.json；此后插件只读写自己的文件，旧文件保持不变（回退保险）。
            self._migrate_legacy_settings_locked()

        activated: list[str] = []
        for pid in list(self._order):
            rec = self._records.get(pid)
            if rec is None or rec.status != M.STATE_INACTIVE or rec.manifest.activation != "startup":
                continue
            try:
                with rec.activation_lock:
                    if rec.status == M.STATE_INACTIVE:
                        self._activate_record_locked(rec)
                        activated.append(pid)
            except AppError as exc:
                logger.warning("插件 %s 启动激活失败：%s", pid, exc.message)
            except Exception as exc:  # noqa: BLE001
                logger.warning("插件 %s 启动激活异常：%s", pid, exc, exc_info=True)
        with self._lock:
            return {
                "profile": self.profile,
                "safe_mode": self.is_safe_mode,
                "order": list(self._order),
                "activated": activated,
                "statuses": self.statuses(),
                "seeded": seed_info,
                "recovered": recovery_info,
            }

    def _persist_profile_defaults(self) -> bool:
        """把解析后的 profile 与 seed 默认启用项放进同一次原子写。"""
        state = self.state_store.get()
        working = copy.deepcopy(state)
        changed = False
        if working.get("profile") != self.profile:
            working["profile"] = self.profile
            changed = True
        official_present = [pid for pid in self._order if pid in OFFICIAL_PLUGIN_ID_SET]
        if self.profile in ("standard", "ops"):
            for pid in official_present:
                if pid not in working["plugins"]:
                    working["plugins"][pid] = {
                        "enabled": True,
                        "consent_digest": None,
                        "pinned": False,
                        "origin": "seed",
                        "install_refs": [],
                    }
                    changed = True
        ops_recovered = False
        if self.profile == "ops":
            if "apphub-services" in self._records:
                entry = working["plugins"].get("apphub-services")
                if entry is None:
                    working["plugins"]["apphub-services"] = {
                        "enabled": True,
                        "consent_digest": None,
                        "pinned": False,
                        "origin": "seed",
                        "install_refs": [],
                    }
                    changed = True
                    ops_recovered = True
                elif not bool(entry.get("enabled")):
                    entry["enabled"] = True
                    changed = True
                    ops_recovered = True
            else:
                logger.warning("ops profile 保底失败：packages/ 或 data/plugins 中未找到 apphub-services")
                self.event_bus.publish(
                    kind="plugin.ops_guard",
                    text="ops 保底未找到 apphub-services 插件包",
                    source="shell",
                    level="warning",
                )
        if not changed and self.state_store.exists():
            return False
        self.state_store.save(working)
        if ops_recovered:
            logger.warning("ops profile 保底：已自动 seed 并启用 apphub-services")
            self.event_bus.publish(
                kind="plugin.ops_guard",
                text="ops 保底恢复了服务和进程插件（apphub-services）",
                source="shell",
                level="warning",
            )
        return True

    def _migrate_legacy_settings_locked(self) -> None:
        mapping = {
            "apphub-theme": {
                "app_title": "app_title",
                "app_subtitle": "app_subtitle",
                "logo": "logo",
            },
            "apphub-services": {
                "tick_interval_s": "tick_interval_s",
                "log_keep_days": "log_keep_days",
                "port_labels": "port_labels",
                "process_labels": "process_labels",
            },
        }
        legacy_path = self.config_dir / "console-settings.json"
        if not legacy_path.is_file():
            return
        for pid, fields in mapping.items():
            if pid not in self._records:
                continue
            try:
                self.settings_hub.migrate_from_legacy(pid, fields, legacy_path)
            except Exception:  # noqa: BLE001 - 迁移失败不影响启动
                logger.warning("插件 %s 旧设置迁移失败（不影响启动）", pid, exc_info=True)

    def run_startup_phases(self) -> dict:
        """按 `recover → reconcile → daemon` 顺序执行阶段回调，各阶段仅首次调用生效。"""
        result: dict[str, int] = {}
        for phase in M.PHASES:
            count = 0
            if phase not in self._ran_phases:
                done_owners = self._phase_done.setdefault(phase, set())
                for cb in self.registry.phase_callbacks(phase):
                    if cb.owner in done_owners:
                        continue
                    ok, message = self._execute_phase_callback(cb)
                    if not ok:
                        rec = self._records.get(cb.owner)
                        if rec is not None:
                            rec.runtime_diagnostics.append(
                                {"code": CODE_PLUGIN_STATE, "message": f"{phase} 阶段：{message}", "phase": phase}
                            )
                        logger.warning("插件 %s 的 %s 阶段回调失败：%s", cb.owner, phase, message)
                    done_owners.add(cb.owner)
                    count += 1
                self._ran_phases.add(phase)
            result[phase] = count
        return result

    def _run_phases_for_owner_after_activation(self, plugin_id: str) -> None:
        """热装/热启插件补跑已经执行过的启动阶段中属于它的回调。"""
        for phase in M.PHASES:
            if phase not in self._ran_phases:
                continue
            done_owners = self._phase_done.setdefault(phase, set())
            if plugin_id in done_owners:
                continue
            callbacks = [cb for cb in self.registry.phase_callbacks(phase) if cb.owner == plugin_id]
            for cb in callbacks:
                ok, message = self._execute_phase_callback(cb)
                if not ok:
                    rec = self._records.get(plugin_id)
                    if rec is not None:
                        rec.runtime_diagnostics.append(
                            {"code": CODE_PLUGIN_STATE, "message": f"{phase} 阶段：{message}", "phase": phase}
                        )
                    logger.warning("插件 %s 的 %s 阶段回调失败：%s", plugin_id, phase, message)
            done_owners.add(plugin_id)

    def _execute_phase_callback(self, cb) -> tuple[bool, str]:
        box: dict[str, Any] = {}
        err: dict[str, BaseException] = {}

        def _run() -> None:
            try:
                box["value"] = cb.callback()
            except BaseException as exc:  # noqa: BLE001 - 原样回传给调度线程
                err["error"] = exc

        worker = threading.Thread(
            target=_run, name=f"plugin-phase-{cb.phase}-{cb.owner}", daemon=True
        )
        worker.start()
        worker.join(timeout=float(self.phase_timeout_s))
        if worker.is_alive():
            return False, f"阶段回调超时（{self.phase_timeout_s:.0f}s）"
        if "error" in err:
            return False, f"阶段回调异常：{err['error']}"
        return True, ""

    def shutdown(self) -> None:
        """按激活逆序 dispose 全部 active 插件。"""
        with self._lock:
            order = list(reversed(self._active_order))
        for pid in order:
            rec = self._records.get(pid)
            if rec is None:
                continue
            with rec.activation_lock:
                self._stop_record(rec, unload=True)
                rec.status = M.STATE_INACTIVE if rec.enabled else M.STATE_DISABLED
        try:
            self.loader.unload_all()
        except Exception:  # noqa: BLE001
            logger.warning("shutdown 清理模块缓存异常", exc_info=True)
        self._active_order.clear()
        self._bump()

    # ------------------------------------------------------------------ 列表/视图（契约 §3）
    def _consent_info(self, rec: _PluginRecord) -> dict:
        try:
            digest = package_digest(rec.package_dir)
        except OSError:
            digest = ""
        permissions = [
            {"id": perm, "label": M.PERMISSION_LABELS.get(perm, perm)}
            for perm in rec.manifest.permissions
        ]
        source = rec.install_refs[0] if rec.install_refs else (rec.origin or "manual")
        return {
            "digest": digest,
            "digestShort": digest[:12],
            "id": rec.plugin_id,
            "version": rec.manifest.version,
            "permissions": permissions,
            "file_count": _count_package_files(rec.package_dir),
            "has_python": bool(rec.manifest.python_entry),
            "source": source,
            "unverified": rec.plugin_id not in OFFICIAL_PLUGIN_ID_SET,
        }

    def _resolve_routes(self) -> tuple[dict[str, tuple], dict[str, list[dict]]]:
        """路由冲突解析：官方优先（10）> 第三方（0），同优先级按 id 字典序；override 优先。"""
        entries: list[tuple[str, _PluginRecord, M.RouteContribution, int]] = []
        for pid in self._order:
            rec = self._records.get(pid)
            if rec is None or rec.status not in (M.STATE_ACTIVE, M.STATE_INACTIVE):
                continue
            for index, route in enumerate(rec.manifest.routes):
                mount = route.replaces or route.path
                entries.append((mount, rec, route, index))
        overrides = (self.state_store.get() or {}).get("route_overrides") or {}
        grouped: dict[str, list[tuple[str, _PluginRecord, M.RouteContribution, int]]] = {}
        for item in entries:
            grouped.setdefault(item[0], []).append(item)
        winners: dict[str, tuple] = {}
        diags: dict[str, list[dict]] = {}
        for mount, items in grouped.items():
            chosen = None
            override_pid = overrides.get(mount)
            if override_pid:
                chosen = next((item for item in items if item[1].plugin_id == override_pid), None)
            if chosen is None:
                def _priority(pid: str) -> int:
                    return 10 if pid in OFFICIAL_PLUGIN_ID_SET else 0

                chosen = sorted(
                    items, key=lambda item: (-_priority(item[1].plugin_id), item[1].plugin_id, item[3])
                )[0]
            winners[mount] = chosen
            for item in items:
                if item is chosen:
                    continue
                diags.setdefault(item[1].plugin_id, []).append(
                    {
                        "code": CODE_PLUGIN_CONFLICT,
                        "message": f"路由 {mount} 由 {chosen[1].plugin_id} 主用，本插件同名路由未挂载",
                    }
                )
        return winners, diags

    def _entry_urls(self, rec: _PluginRecord) -> tuple[str, str, str]:
        web_entry = rec.manifest.web_entry
        if not web_entry:
            return "", "", ""
        base = f"/plugin-assets/{rec.dir_name}/"
        rel = web_entry[len("web/") :] if web_entry.startswith("web/") else Path(web_entry).name
        entry_url = base + rel.lstrip("/")
        css_path = rec.package_dir / "web" / "style.css"
        css_url = base + "style.css" if css_path.is_file() else ""
        return base, entry_url, css_url

    def _declared_contributions(self, rec: _PluginRecord) -> dict:
        manifest = rec.manifest
        return {
            "nav": [item.to_dict() for item in manifest.nav],
            "routes": [item.to_dict() for item in manifest.routes],
            "settingsTabs": [item.to_dict() for item in manifest.settings_tabs],
            "slots": [item.to_dict() for item in manifest.slots],
            "capabilities": [item.to_dict() for item in manifest.capabilities],
        }

    def _plugin_view(
        self,
        rec: _PluginRecord,
        winners: dict[str, tuple],
        route_diags: dict[str, list[dict]],
    ) -> dict:
        manifest = rec.manifest
        status = rec.status
        base_url, entry_url, css_url = self._entry_urls(rec)
        active_scope = status in (M.STATE_ACTIVE, M.STATE_INACTIVE)
        contributes: dict[str, list[dict]] = {
            "nav": [],
            "routes": [],
            "settingsTabs": [],
            "slots": [],
            "capabilities": [],
        }

        if active_scope:
            # ---- nav：visibleWhen 由 capabilities.invoke 求值，严格 `is True` 才算可见
            for nav in manifest.nav:
                visible = active_scope
                if nav.visible_when:
                    visible = False
                    try:
                        value = self.capabilities.invoke(nav.visible_when, {}, False)
                        visible = value is True
                    except Exception:  # noqa: BLE001 - 能力未绑定/抛错一律视为不可见
                        visible = False
                contributes["nav"].append(
                    {
                        "pluginId": rec.plugin_id,
                        "path": nav.path,
                        "label": nav.label,
                        "icon": nav.icon,
                        "group": nav.group,
                        "order": nav.order,
                        "visible": visible,
                        "entryUrl": entry_url,
                    }
                )
            # ---- routes：带冲突解析结果 effective 与 replaces 后的 mountPath
            for index, route in enumerate(manifest.routes):
                mount = route.replaces or route.path
                winner = winners.get(mount)
                effective = (
                    winner is not None
                    and winner[1].plugin_id == rec.plugin_id
                    and winner[3] == index
                )
                contributes["routes"].append(
                    {
                        "pluginId": rec.plugin_id,
                        "path": route.path,
                        "mountPath": mount,
                        "title": route.title,
                        "keywords": list(route.keywords),
                        "mode": route.mode,
                        "componentExport": route.component_export,
                        "keepAlive": route.keep_alive,
                        "replaces": route.replaces,
                        "effective": bool(effective),
                        "entryUrl": entry_url,
                    }
                )
            # ---- settingsTabs
            for tab in manifest.settings_tabs:
                contributes["settingsTabs"].append(
                    {
                        "pluginId": rec.plugin_id,
                        "id": tab.id,
                        "title": tab.title,
                        "icon": tab.icon,
                        "order": tab.order,
                        "mode": tab.mode,
                        "componentExport": tab.component_export,
                        "schema": tab.schema,
                        "entryUrl": entry_url,
                    }
                )
            # ---- slots：active 用 SlotRegistry 实际接受的条目；inactive 用 manifest 声明
            if status == M.STATE_ACTIVE:
                for slot_name, entries in self.slots.all_slots().items():
                    for entry in entries:
                        if entry.get("pluginId") != rec.plugin_id:
                            continue
                        contributes["slots"].append(
                            {
                                "pluginId": rec.plugin_id,
                                "slot": entry.get("slot", slot_name),
                                "mode": entry.get("mode", "append"),
                                "priority": entry.get("priority", 100),
                                "entryMode": entry.get("entryMode", "component"),
                                "componentExport": entry.get("componentExport", ""),
                                "entryUrl": entry_url,
                            }
                        )
            else:
                for slot in manifest.slots:
                    contributes["slots"].append(
                        {
                            "pluginId": rec.plugin_id,
                            "slot": slot.slot,
                            "mode": slot.mode,
                            "priority": slot.priority,
                            "entryMode": slot.entry_mode,
                            "componentExport": slot.component_export,
                            "entryUrl": entry_url,
                        }
                    )
            # ---- capabilities：manifest 声明 + 实际注册（bound 反映 handler 是否已绑定）
            seen: set[str] = set()
            for cap in manifest.capabilities:
                fqn = manifest.fqn(cap.object, cap.action)
                entry = self.capabilities.get(fqn)
                bound = entry is not None and entry.owner == rec.plugin_id
                contributes["capabilities"].append(
                    {
                        "pluginId": rec.plugin_id,
                        "fqn": fqn,
                        "object": cap.object,
                        "action": cap.action,
                        "title": cap.title,
                        "description": cap.description,
                        "dangerous": cap.dangerous,
                        "bound": bool(bound),
                    }
                )
                seen.add(fqn)
            for entry in self.capabilities.list_entries(owner=rec.plugin_id):
                if entry.fqn in seen:
                    continue
                contributes["capabilities"].append(
                    {
                        "pluginId": rec.plugin_id,
                        "fqn": entry.fqn,
                        "object": entry.object,
                        "action": entry.action,
                        "title": entry.title,
                        "description": entry.description,
                        "dangerous": entry.dangerous,
                        "bound": True,
                    }
                )

        diagnostics: list[dict] = [dict(item) for item in rec.plan_diagnostics]
        diagnostics.extend(dict(item) for item in rec.runtime_diagnostics)
        diagnostics.extend(
            dict(item) for item in self.slots.diagnostics if item.get("plugin_id") == rec.plugin_id
        )
        diagnostics.extend(dict(item) for item in route_diags.get(rec.plugin_id, []))

        return {
            "id": rec.plugin_id,
            "name": manifest.name,
            "version": manifest.version,
            "apiVersion": manifest.api_version,
            "status": status,
            "enabled": rec.enabled,
            "activation": manifest.activation,
            "origin": rec.origin,
            "pinned": rec.pinned,
            "consent_digest": rec.consent_digest,
            "consent": self._consent_info(rec) if status == M.STATE_PENDING_CONSENT else None,
            "error": dict(rec.error) if rec.error else None,
            "diagnostics": diagnostics,
            "permissions": list(manifest.permissions),
            "permission_labels": {perm: M.PERMISSION_LABELS.get(perm, perm) for perm in manifest.permissions},
            "webBaseUrl": base_url,
            "entryUrl": entry_url,
            "webCssUrl": css_url,
            "dirName": rec.dir_name,
            "contributes": contributes,
            "declared": self._declared_contributions(rec),
        }

    def _view_for(self, rec: _PluginRecord) -> dict:
        winners, route_diags = self._resolve_routes()
        return self._plugin_view(rec, winners, route_diags)

    def _list_with_resolution(self) -> tuple[list[dict], dict[str, tuple], dict[str, list[dict]]]:
        winners, route_diags = self._resolve_routes()
        views = [
            self._plugin_view(self._records[pid], winners, route_diags)
            for pid in self._order
            if pid in self._records
        ]
        return views, winners, route_diags

    def list_plugins(self) -> list[dict]:
        views, _winners, _diags = self._list_with_resolution()
        return views

    def get_plugin(self, plugin_id: str) -> dict:
        rec = self._require(plugin_id)
        return self._view_for(rec)

    def list_plugins_payload(self) -> dict:
        with self._lock:
            views, winners, route_diags = self._list_with_resolution()
            state = self.state_store.get()
            diagnostics: list[dict] = []
            for item in self._scan_diagnostics:
                entry = dict(item)
                entry.setdefault("plugin_id", "")
                diagnostics.append(entry)
            for pid in self._order:
                rec = self._records.get(pid)
                if rec is None:
                    continue
                for diag in rec.plan_diagnostics:
                    entry = dict(diag)
                    entry.setdefault("plugin_id", pid)
                    diagnostics.append(entry)
                for diag in rec.runtime_diagnostics:
                    entry = dict(diag)
                    entry.setdefault("plugin_id", pid)
                    diagnostics.append(entry)
            for diag in self.slots.diagnostics:
                diagnostics.append(dict(diag))
            for pid, items in route_diags.items():
                for diag in items:
                    entry = dict(diag)
                    entry.setdefault("plugin_id", pid)
                    diagnostics.append(entry)
            return {
                "revision": self.revision,
                "plugins": views,
                "diagnostics": diagnostics,
                "route_overrides": dict(state.get("route_overrides") or {}),
                "preferred_providers": dict(state.get("preferred_providers") or {}),
                "root_claimed": any(mount == "/" for mount in winners),
                "profile": self.profile,
                "safe_mode": self.is_safe_mode,
            }

    def available_packages(self) -> list[dict]:
        installed_versions = self._installed_versions()
        items = available_official_packages(self.packages_dir)
        for item in items:
            versions = installed_versions.get(item["id"], [])
            item["installed"] = bool(versions)
            item["installedVersion"] = versions[0] if versions else ""
            # 兼容 HTTP 层把 package_id 解析成 dir_path 的多种字段命名
            item.setdefault("package_id", item.get("packageId", item.get("dirName", "")))
            item.setdefault("dir_name", item.get("dirName", ""))
            item.setdefault("dir_path", item.get("path", ""))
        return items

    def plugin_packages_bridge(self) -> PluginPackageBridge:
        """应用包 → 插件库部署桥（始终存在，注册为 `apphub.plugin-packages` 服务）。"""
        return self._package_bridge


__all__ = [
    "PluginRuntime",
    "OFFICIAL_PREFIXES",
    "build_host_paths",
    "DEFAULT_REGISTER_TIMEOUT_S",
    "DEFAULT_PHASE_TIMEOUT_S",
]
