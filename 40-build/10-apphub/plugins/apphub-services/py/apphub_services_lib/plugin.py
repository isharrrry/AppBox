"""apphub-services 官方插件入口（startup）。

职责：
1. 构造服务监督器 `Supervisor`（清单来自 `config/services.yaml` + `services.local.yaml`
   + 可选的应用托管覆盖层 `apphub.service-overlay-source`）；
2. 绑定 §4.6 的 7 个官方槽前缀、共 26 条路由；
3. 注册跨插件服务 `apphub.service-control`（给 apphub-apps 停服务/重载）与
   `apphub.service-summary`（给 apphub-resource 上报摘要）；
4. 注册 5 个 MCP/能力入口（`service.list/start/stop/logs`、`port.list`）；
5. 启动阶段：recover 阶段接续上次拉起的进程；daemon 阶段清理旧日志并启动看门狗线程。

严守插件 import 白名单：只依赖标准库、fastapi/pydantic、`apphub.plugin_sdk`、
`apphub.application.shared` 与本插件包内相对模块。
"""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from pathlib import Path

from apphub.plugin_sdk import (
    CODE_BAD_REQUEST,
    SERVICE_SERVICE_CONTROL,
    SERVICE_SERVICE_OVERLAY_SOURCE,
    SERVICE_SERVICE_SUMMARY,
    STATUS_FAILED,
    STATUS_RUNNING,
    AppError,
    get_env,
    ResourceReportConfig,
)

from .http.services_routes import build_service_routers
from .outbound.memory_store import MemoryStore
from .outbound.port_labels import (
    DEFAULT_PORT_LABELS,
    lookup as lookup_port_label,
    normalize as normalize_port_labels,
)
from .outbound.platform import make_platform
from .outbound.process import ProcessSupervisor
from .outbound.process_labels import (
    DEFAULT_PROCESS_LABELS,
    lookup as lookup_process_label,
    normalize as normalize_process_labels,
)
from .scheduler.loop import WatchdogLoop
from .services.config import ConsoleConfig, load_config
from .services.service_store import ServiceStore
from .supervisor.usecase import Supervisor

PLUGIN_ID = "apphub-services"

logger = logging.getLogger("apphub.plugin.apphub-services")


def _load_base_config(config_path: Path, local_path: Path, repo_root: Path) -> ConsoleConfig:
    """读基线 + 本地清单；基线缺失（例如隔离数据目录里的全新 standard）时按空清单降级。

    真实部署的 `config/services.yaml` 永远存在；测试/全新实例只隔离了数据目录时，
    没有清单不等于插件坏了——返回空条目并带一条 warning，服务插件仍可正常启停与提供接口。
    """
    if config_path.is_file():
        return load_config(config_path, repo_root=repo_root, local_path=local_path)
    return ConsoleConfig(
        repo_root=repo_root,
        services=(),
        tick_interval_s=3.0,
        warnings=(f"未找到服务清单：{config_path}（按空清单启动）",),
        resource_report=ResourceReportConfig(),
    )


def service_extensions(states: list) -> list[dict]:
    """条目摘要：合成**一条**文本，`extensions` 一行就够，不铺成四行。

    与旧 `application/telemetry/resource.py` 的 `service_extensions` 输出格式完全一致：
    `{total} 个条目 · {running} 运行[ · {failed} 失败] · {watching} 值守`。
    放在本插件内实现，避免跨插件 import 资源插件（服务摘要归服务插件，
    资源插件通过 `apphub.service-summary` 端口来取）。
    """
    total = len(states)
    running = sum(1 for state in states if state.status == STATUS_RUNNING)
    failed = sum(1 for state in states if state.status == STATUS_FAILED)
    watching = sum(1 for state in states if state.watchdog and not state.watch_suppressed)
    parts = [f"{total} 个条目", f"{running} 运行"]
    if failed:
        parts.append(f"{failed} 失败")
    parts.append(f"{watching} 值守")
    return [{"key": "deploy_summary", "label": "条目", "unit": "", "value": " · ".join(parts)}]


def resolve_port_labels(raw) -> tuple:
    """把设置里的 `port_labels` 规整成标签元组；缺省/写坏都回退内置默认。

    - `None`（从未自定义）→ 内置默认表；
    - `[]`（显式清空）→ 空元组，语义是「一条都不要」；
    - 写坏（手工改坏 settings.json）→ 回退默认并告警，不让端口页整表失效。
    """
    if raw is None:
        return DEFAULT_PORT_LABELS
    try:
        return normalize_port_labels(raw)
    except (TypeError, ValueError):
        logger.warning("port_labels 设置非法，已回退内置默认", exc_info=True)
        return DEFAULT_PORT_LABELS


def resolve_process_labels(raw) -> tuple:
    """把设置里的 `process_labels` 规整成标签元组；语义同 `resolve_port_labels`。"""
    if raw is None:
        return DEFAULT_PROCESS_LABELS
    try:
        return normalize_process_labels(raw)
    except (TypeError, ValueError):
        logger.warning("process_labels 设置非法，已回退内置默认", exc_info=True)
        return DEFAULT_PROCESS_LABELS


class _ControlPort:
    """`apphub.service-control` 端口实现：给 apphub-apps 停服务、查运行、重载清单。"""

    def __init__(self, supervisor: Supervisor, watchdog: WatchdogLoop, reload_fn) -> None:
        self._supervisor = supervisor
        self._watchdog = watchdog
        self._reload_fn = reload_fn

    def stop(self, service_id: str) -> dict:
        return self._supervisor.stop(service_id)

    def is_running(self, service_id: str) -> bool:
        try:
            return self._supervisor.service(service_id).get("status") == STATUS_RUNNING
        except Exception:  # 条目已被删/清单里没有：按「没在运行」处理
            return False

    def reload_from_overlay(self) -> dict:
        self._reload_fn()
        return {"reloaded": True, "services": len(self._supervisor.services())}

    def health(self) -> dict:
        """壳 `/api/health` 需要的看门狗状态（可选方法，见契约 §4）。"""
        return {
            "running": bool(self._watchdog and self._watchdog.running),
            "interval_s": float(self._watchdog.interval_s) if self._watchdog else 0.0,
        }

    def current_specs(self) -> list:
        """当前生效的条目定义（含应用托管条目），供 apphub-apps 部署预览判断手工条目冲突。"""
        try:
            return list(self._supervisor.services())
        except Exception:  # noqa: BLE001 - 只读探测失败按空处理
            return []


class _SummaryPort:
    """`apphub.service-summary` 端口实现：给资源上报提供条目摘要扩展。"""

    def __init__(self, store: MemoryStore, supervisor: Supervisor) -> None:
        self._store = store
        self._supervisor = supervisor

    def extensions(self) -> list[dict]:
        return service_extensions([self._store.state(spec.id) for spec in self._supervisor.services()])


def _safe_emit(ctx, service_id: str, kind: str, text: str) -> None:
    """把条目事件转发到壳 EventBus；事件总线/上下文异常绝不能拖垮起停动作。"""
    try:
        ctx.emit_event(str(kind), str(text), service_id=str(service_id or ""))
    except Exception:  # noqa: BLE001 - 发事件是旁路
        logger.warning("服务事件转发到事件总线失败（已忽略）", exc_info=True)


def _watchdog_enabled() -> bool:
    """环境变量 `APPHUB_WATCHDOG=0` 时不起线程（沿用 `Settings.from_env` 口径）。"""
    return get_env("WATCHDOG", "1") not in ("0", "false", "False")


def _resolve_tick_interval(settings: dict, config) -> float:
    """巡检周期优先级：环境变量 `TICK_S` > 插件设置 `tick_interval_s` > 清单值。"""
    raw_env = str(get_env("TICK_S", "") or "").strip()
    if raw_env:
        try:
            value = float(raw_env)
            if value > 0:
                return value
        except ValueError:
            logger.warning("环境变量 TICK_S 不是合法数字：%r，继续按设置/清单取值", raw_env)
    raw_setting = settings.get("tick_interval_s") if isinstance(settings, dict) else None
    if raw_setting not in (None, ""):
        try:
            value = float(raw_setting)
            if value > 0:
                return value
        except (TypeError, ValueError):
            logger.warning("插件设置 tick_interval_s 不是合法数字：%r，继续按清单取值", raw_setting)
    return float(config.tick_interval_s)


def register(ctx):
    """插件激活入口：装配服务域、绑定路由/服务/能力、登记启动阶段回调。"""
    host_paths = ctx.host_paths
    config_dir = Path(host_paths["config_dir"])
    repo_root = Path(host_paths["repo_root"])
    data_root = Path(host_paths["data_root"])
    config_path = config_dir / "services.yaml"
    local_path = config_dir / "services.local.yaml"
    # 日志目录沿用 apphub/logs：data_root 默认是 <apphub>/data，其父目录即 <apphub>。
    logs_dir = data_root.parent / "logs"

    # ---------------------------------------------------------- 设置读取（每轮取最新）
    def raw_settings() -> dict:
        try:
            values = ctx.get_settings()
        except Exception:  # noqa: BLE001 - 上下文失效/设置未就绪时按空设置降级
            return {}
        return values if isinstance(values, dict) else {}

    # 标签解析缓存：SettingsHub 每次读都回新 dict，这里按其 JSON 内容判断是否要重解析，
    # 避免端口表几十行每行都重新 normalize 一遍。
    label_cache: dict[str, object] = {
        "port_key": object(),
        "port_labels": DEFAULT_PORT_LABELS,
        "process_key": object(),
        "process_labels": DEFAULT_PROCESS_LABELS,
    }

    def _raw_key(raw) -> str:
        try:
            return json.dumps(raw, sort_keys=True, ensure_ascii=False)
        except (TypeError, ValueError):
            return repr(raw)

    def port_labels_now() -> tuple:
        raw = raw_settings().get("port_labels")
        key = _raw_key(raw)
        if key != label_cache["port_key"]:
            label_cache["port_key"] = key
            label_cache["port_labels"] = resolve_port_labels(raw)
        return label_cache["port_labels"]  # type: ignore[return-value]

    def process_labels_now() -> tuple:
        raw = raw_settings().get("process_labels")
        key = _raw_key(raw)
        if key != label_cache["process_key"]:
            label_cache["process_key"] = key
            label_cache["process_labels"] = resolve_process_labels(raw)
        return label_cache["process_labels"]  # type: ignore[return-value]

    # ---------------------------------------------------------- 覆盖层（可选消费）
    def overlay():
        try:
            return ctx.get_service(SERVICE_SERVICE_OVERLAY_SOURCE)
        except Exception:  # noqa: BLE001 - 取服务失败按无覆盖层
            return None

    def augment(specs: list) -> list:
        provider = overlay()
        if provider is None:
            return list(specs)
        try:
            return list(provider.augment_specs(list(specs)))
        except Exception:  # noqa: BLE001 - 覆盖层坏了按纯 YAML 降级，不拦服务插件启用
            logger.warning("应用托管覆盖层合入失败，按纯 YAML 清单加载", exc_info=True)
            return list(specs)

    def overlay_signature() -> tuple:
        provider = overlay()
        if provider is None:
            return (0, 0.0)
        try:
            return tuple(provider.overlay_signature())
        except Exception:  # noqa: BLE001
            return (0, 0.0)

    # ---------------------------------------------------------- 装配
    base_config = _load_base_config(config_path, local_path, repo_root)
    initial_cfg = replace(base_config, services=tuple(augment(list(base_config.services))))
    service_store = ServiceStore(config_path, local_path)

    actual_platform = make_platform()
    processes = ProcessSupervisor(
        actual_platform,
        logs_dir,
        runstate_path=config_dir / "runstate.json",
    )
    store = MemoryStore(event_listener=lambda sid, kind, text: _safe_emit(ctx, sid, kind, text))
    # 清单里的 watchdog 只是「默认开关」，运行期以状态仓为准：这里播种一次。
    for spec in initial_cfg.services:
        store.update(spec.id, watchdog=spec.watchdog, mode=spec.default_mode)

    supervisor = Supervisor(
        config=initial_cfg,
        processes=processes,
        ports=actual_platform.ports,
        store=store,
        platform=actual_platform,
        # 端口/进程标签是展示配置，每次取值都读最新插件设置，设置页改完立即作用于
        # 下一轮端口扫描（不用重启）。
        port_labeler=lambda port: lookup_port_label(port_labels_now(), port),
        process_labeler=lambda name: lookup_process_label(process_labels_now(), name),
    )

    # ---------------------------------------------------------- 清单热重载（含覆盖层）
    reload_cache: dict[str, object] = {"token": None, "config": None}

    def config_token() -> tuple:
        return (service_store.cache_token(), overlay_signature())

    def reload_config():
        """重新读一遍清单（基线 + 界面改动 + 应用托管覆盖层），给保存后立即生效用。

        按 `(service_store.cache_token(), overlay_sig())` 缓存：文件与覆盖层都没变时
        直接返回上次结果，不重复解析 YAML。
        """
        token = config_token()
        cached = reload_cache["config"]
        if reload_cache["token"] == token and cached is not None:
            return cached
        base = _load_base_config(config_path, local_path, repo_root)
        cfg = replace(base, services=tuple(augment(list(base.services))))
        supervisor.reload_config(cfg)
        reload_cache["token"] = config_token()
        reload_cache["config"] = cfg
        return cfg

    # ---------------------------------------------------------- 看门狗（daemon 阶段再启动线程）
    watchdog = WatchdogLoop(
        supervisor=supervisor,
        interval_s=_resolve_tick_interval(raw_settings(), initial_cfg),
    )

    # ---------------------------------------------------------- 路由（7 个官方槽前缀）
    platform_facade = ctx.platform
    icon_for_cmd = getattr(platform_facade, "icon_for_cmd", None)
    pick_path = getattr(platform_facade, "pick_path", None)
    routers = build_service_routers(
        supervisor,
        watchdog,
        service_store,
        repo_root,
        reload_config,
        icon_for_cmd,
        pick_path,
        store,
    )
    for prefix, router in routers.items():
        ctx.register_router(router, prefix=prefix)

    # ---------------------------------------------------------- 跨插件服务端口
    control_port = _ControlPort(supervisor, watchdog, reload_config)
    ctx.register_service(SERVICE_SERVICE_CONTROL, control_port)
    ctx.register_service(SERVICE_SERVICE_SUMMARY, _SummaryPort(store, supervisor))

    # ---------------------------------------------------------- 能力（附录 B 的 5 个服务工具）
    def require_service_id(args: dict) -> str:
        service_id = str(args.get("service_id") or "").strip()
        if not service_id:
            raise AppError(CODE_BAD_REQUEST, "缺少参数：service_id", field="service_id")
        return service_id

    def cap_service_list(_args: dict):
        return supervisor.catalog()

    def cap_service_start(args: dict):
        service_id = require_service_id(args)
        return supervisor.start(
            service_id,
            mode=args.get("mode"),
            force=bool(args.get("force", False)),
        )

    def cap_service_stop(args: dict):
        service_id = require_service_id(args)
        return supervisor.stop(service_id)

    def cap_service_logs(args: dict):
        service_id = require_service_id(args)
        try:
            lines = int(args.get("lines") or 200)
        except (TypeError, ValueError):
            lines = 200
        return supervisor.tail(service_id, lines=max(10, min(lines, 5000)))

    def cap_port_list(_args: dict):
        return supervisor.ports()

    capability_defs = (
        (
            {
                "object": "service",
                "action": "list",
                "title": "列出服务条目",
                "description": "列出受管服务条目的运行状态、端口占用与清单告警",
                "dangerous": False,
            },
            cap_service_list,
        ),
        (
            {
                "object": "service",
                "action": "start",
                "title": "启动服务",
                "description": "启动指定服务条目，可指定启动方式或强制占用声明端口",
                "dangerous": False,
            },
            cap_service_start,
        ),
        (
            {
                "object": "service",
                "action": "stop",
                "title": "停止服务",
                "description": "停止指定服务条目并结束其进程树",
                "dangerous": False,
            },
            cap_service_stop,
        ),
        (
            {
                "object": "service",
                "action": "logs",
                "title": "读取服务日志",
                "description": "读取指定服务条目最近的日志（行数夹紧到 10~5000）",
                "dangerous": False,
            },
            cap_service_logs,
        ),
        (
            {
                "object": "port",
                "action": "list",
                "title": "列出监听端口",
                "description": "列出本机监听端口及其来源归属（受管条目/端口标签/进程标签）",
                "dangerous": False,
            },
            cap_port_list,
        ),
    )
    for definition, handler in capability_defs:
        ctx.register_capability(definition, handler)

    # ---------------------------------------------------------- 启动阶段
    def on_recover() -> None:
        """接续上一次运行：必须在看门狗启动**之前**做，否则第一轮巡检会重复拉起。"""
        try:
            recovered = supervisor.recover()
        except Exception:  # noqa: BLE001 - 接续是增强能力，不能因此起不来
            logger.warning("运行态接续失败（不影响启动）", exc_info=True)
            return
        if isinstance(recovered, dict):
            restored = recovered.get("restored") or []
            dropped = recovered.get("dropped") or []
            if restored:
                ctx.log("info", f"已接续 {len(restored)} 个重启前拉起的进程")
            if dropped:
                ctx.log("info", f"丢弃 {len(dropped)} 条过期运行态记录")

    def on_daemon() -> None:
        """daemon 阶段：清旧日志 + 启动看门狗线程（环境变量关闭时不起线程）。"""
        settings = raw_settings()
        try:
            keep_days = int(settings.get("log_keep_days") or 0)
        except (TypeError, ValueError):
            keep_days = 0
        if keep_days > 0:
            try:
                removed = processes.prune_logs(keep_days)
                if removed:
                    ctx.log("info", f"清理了 {removed} 个超过 {keep_days} 天的日志文件")
            except Exception:  # noqa: BLE001 - 清理失败不影响值守
                logger.warning("日志清理失败（不影响看门狗）", exc_info=True)
        interval = _resolve_tick_interval(settings, initial_cfg)
        watchdog.set_interval(interval)
        if _watchdog_enabled():
            try:
                watchdog.start()
                ctx.log("info", f"看门狗线程已启动，巡检周期 {interval:g}s")
            except Exception:  # noqa: BLE001
                logger.warning("看门狗线程启动失败", exc_info=True)
        else:
            ctx.log("info", "看门狗已通过环境变量关闭，不启动巡检线程")

    ctx.on_phase("recover", on_recover)
    ctx.on_phase("daemon", on_daemon)
    ctx.log("info", "服务和进程插件已激活")

    # ---------------------------------------------------------- 释放（幂等）
    disposed = {"value": False}

    def dispose() -> None:
        if disposed["value"]:
            return
        disposed["value"] = True
        try:
            watchdog.stop()
        except Exception:  # noqa: BLE001
            logger.warning("停止看门狗线程失败", exc_info=True)
        try:
            supervisor.shutdown()
        except Exception:  # noqa: BLE001
            logger.warning("关闭服务监督器失败", exc_info=True)

    return dispose


__all__ = [
    "PLUGIN_ID",
    "register",
    "service_extensions",
    "resolve_port_labels",
    "resolve_process_labels",
]
