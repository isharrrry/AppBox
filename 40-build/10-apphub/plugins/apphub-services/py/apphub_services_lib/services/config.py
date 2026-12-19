"""清单加载：把 `config/services.yaml` 解析成不可变清单。

路径一律相对**项目根**书写（如 `apps/demo-web`），项目根来源优先级：
1. 环境变量 `APPHUB_REPO`（兼容旧名 `DEPLOYHUB_REPO`）；
2. 调用方传入的 `repo_root`（缺省为运行 home）。

`cwd` 不存在不是致命错误：配置可能先于模块落地（例如某业务模块还没创建），
加载时只记 `warnings`，真正拉起时才报 6005。
"""

from dataclasses import dataclass
from pathlib import Path


from apphub.application.shared.errors import CODE_BAD_CONFIG, CODE_NOT_FOUND, AppError
from apphub.application.shared.models import LegendItem, ModeSpec, ServiceSpec
from apphub.plugin_sdk import ResourceReportConfig
from apphub.plugin_sdk import get_env
from apphub.plugin_sdk import load_yaml

ENV_REPO = "APPHUB_REPO"
DEFAULT_TICK_S = 3.0
DEFAULT_INTERVAL_S = 5.0
DEFAULT_STARTUP_TIMEOUT_S = 90.0


@dataclass(frozen=True)
class ConsoleConfig:
    """一次加载的结果：仓根、条目、全局轮询周期、告警。"""

    repo_root: Path
    services: tuple[ServiceSpec, ...]
    tick_interval_s: float
    warnings: tuple[str, ...]
    # 资源上报（资源接收端）：缺省关闭，一个字节都不发。
    resource_report: ResourceReportConfig

    def by_id(self, service_id: str) -> ServiceSpec:
        for service in self.services:
            if service.id == service_id:
                return service
        raise AppError(CODE_NOT_FOUND, f"清单里没有条目：{service_id}", field="service_id")


def default_repo_root(config_path: Path) -> Path:
    """`<home>/config/services.yaml` → `<home>`；不再假设固定四层目录结构。"""
    path = Path(config_path).resolve()
    return path.parent.parent if path.parent.name == "config" else path.parent


def load_config(
    path: Path, *, repo_root: Path | None = None, local_path: Path | None = None
) -> ConsoleConfig:
    """读 YAML 并逐条校验；任何结构错误都抛 6007，不半装配。

    `local_path` 给了就与基线合并（`config/services.local.yaml`，界面写的那份）：
    同 id 覆盖、新 id 追加在末尾、`deleted` 里的 id 剔除。不给则行为与从前完全一致。
    """
    raw = load_yaml(path.read_text(encoding="utf-8")) if path.is_file() else None
    if not isinstance(raw, dict):
        raise AppError(CODE_BAD_CONFIG, f"清单不可解析：{path}", field="config")

    root = Path(get_env("REPO", "") or (repo_root or default_repo_root(path))).resolve()
    warnings: list[str] = []

    entries = raw.get("services")
    if not isinstance(entries, list) or not entries:
        raise AppError(CODE_BAD_CONFIG, "services 必须是非空列表", field="services")

    services: list[ServiceSpec] = []
    seen: set[str] = set()
    for item in entries:
        service = _parse_service(item, root, warnings)
        if service.id in seen:
            raise AppError(CODE_BAD_CONFIG, f"条目 id 重复：{service.id}", field="services")
        seen.add(service.id)
        services.append(service)

    if local_path is not None:
        services = list(_apply_local(services, Path(local_path), root, warnings))

    return ConsoleConfig(
        repo_root=root,
        services=tuple(services),
        tick_interval_s=float(raw.get("tick_interval_s", DEFAULT_TICK_S)),
        warnings=tuple(warnings),
        resource_report=_parse_resource_report(raw.get("resource_report"), warnings),
    )


def _apply_local(
    services: list[ServiceSpec], local_path: Path, root: Path, warnings: list[str]
) -> list[ServiceSpec]:
    """把界面改动合并进基线清单。

    这一路**坏文件只记警告、不抛错**：控制台本身就是修这份文件的工具，让它起不来
    等于把唯一的修理入口也锁了。严格校验在 `ServiceStore` 的写路径上（那里半写入
    比报错更糟）。
    """
    if not local_path.is_file():
        return services
    try:
        raw = load_yaml(local_path.read_text(encoding="utf-8"))
    except Exception as exc:
        warnings.append(f"本地改动文件读不了，已按纯基线加载：{local_path}（{exc}）")
        return services
    if raw is None:
        return services
    if not isinstance(raw, dict):
        warnings.append(f"本地改动文件必须是映射，已按纯基线加载：{local_path}")
        return services

    entries = raw.get("services")
    deleted_raw = raw.get("deleted")
    entries = [] if entries is None else entries
    deleted_raw = [] if deleted_raw is None else deleted_raw
    if not isinstance(entries, list) or not isinstance(deleted_raw, list):
        warnings.append(f"本地改动文件的 services / deleted 必须是列表，已按纯基线加载：{local_path}")
        return services

    deleted = {str(item).strip() for item in deleted_raw if str(item).strip()}
    order = [service.id for service in services]
    by_id = {service.id: service for service in services}
    overridden: set[str] = set()
    for index, item in enumerate(entries, start=1):
        try:
            service = _parse_service(item, root, warnings)
        except AppError as exc:
            warnings.append(f"本地改动第 {index} 项无法解析，已跳过：{exc.message}")
            continue
        if service.id in overridden:
            warnings.append(f"本地改动里 id 重复（后一条生效）：{service.id}")
        overridden.add(service.id)
        if service.id not in by_id:
            order.append(service.id)
        by_id[service.id] = service

    # 基线是逐条解析完才合并这份文件的，所以被 deleted 的条目可能已经报过
    # 「工作目录不存在」一类的告警。条目都不在清单里了，告警也要一并撤掉，
    # 否则界面会长期挂着点不开的假告警。
    if deleted:
        warnings[:] = [
            warning
            for warning in warnings
            if not any(
                warning.startswith(f"{service_id}.") or warning.startswith(f"{service_id}:")
                for service_id in deleted
            )
        ]

    return [by_id[service_id] for service_id in order if service_id not in deleted]



def _parse_resource_report(raw, warnings: list[str]) -> ResourceReportConfig:
    """解析 `resource_report:` 段；非法值回退默认并发告警。

    上报是旁路，不能因为这一段写错就让控制台起不来 —— 这与「清单结构错误一律
    6007」不同：那是服务条目本身坏了，这里是可选功能。
    """
    config = ResourceReportConfig()
    if raw is None:
        return config
    if not isinstance(raw, dict):
        warnings.append("resource_report: 必须是映射，已按默认值处理（上报关闭）")
        return config
    try:
        config = ResourceReportConfig(
            enabled=bool(raw.get("enabled", False)),
            url=str(raw.get("url") or config.url).strip(),
            token=str(raw.get("token") or ""),
            node_id=str(raw.get("node_id") or "").strip(),
            role=str(raw.get("role") or config.role).strip(),
            interval_s=float(raw.get("interval_s", config.interval_s)),
            include_services=bool(raw.get("include_services", True)),
        )
        config.validate()
    except (TypeError, ValueError) as exc:
        warnings.append(f"resource_report 配置非法（{exc}），已回退默认值并关闭上报")
        return ResourceReportConfig()
    return config


def _parse_service(item: dict, root: Path, warnings: list[str]) -> ServiceSpec:
    if not isinstance(item, dict):
        raise AppError(CODE_BAD_CONFIG, "services 的每一项必须是映射", field="services")
    service_id = str(item.get("id") or "").strip()
    if not service_id:
        raise AppError(CODE_BAD_CONFIG, "条目缺少 id", field="services")

    modes_raw = item.get("modes")
    if not isinstance(modes_raw, dict) or not modes_raw:
        raise AppError(CODE_BAD_CONFIG, f"{service_id}: modes 必须是非空映射", field="modes")

    modes: dict[str, ModeSpec] = {}
    for key, mode_raw in modes_raw.items():
        if not isinstance(mode_raw, dict):
            raise AppError(CODE_BAD_CONFIG, f"{service_id}.{key}: 必须是映射", field="modes")
        cwd_literal = str(mode_raw.get("cwd") or "")
        cwd = (root / cwd_literal).resolve()
        if not cwd.is_dir():
            warnings.append(f"{service_id}.{key}: 工作目录不存在（拉起时会报 6005）：{cwd}")
        ports = tuple(int(port) for port in (mode_raw.get("ports") or ()))
        modes[str(key)] = ModeSpec(
            key=str(key),
            label=str(mode_raw.get("label") or key),
            cwd=str(cwd),
            cmd=str(mode_raw.get("cmd") or "").strip(),
            ports=ports,
            url=str(mode_raw.get("url") or ""),
            env={str(k): str(v) for k, v in (mode_raw.get("env") or {}).items()},
            ports_fixed=bool(mode_raw.get("ports_fixed", True)),
            executable=str(mode_raw.get("executable") or "").strip(),
            args=tuple(str(arg) for arg in (mode_raw.get("args") or ())),
            inherit_env=bool(mode_raw.get("inherit_env", True)),
        )

    default_mode = str(item.get("default_mode") or next(iter(modes)))
    if default_mode not in modes:
        raise AppError(
            CODE_BAD_CONFIG,
            f"{service_id}: default_mode={default_mode!r} 不在 modes 里",
            field="default_mode",
        )

    return ServiceSpec(
        id=service_id,
        label=str(item.get("label") or service_id),
        group=str(item.get("group") or "未分组"),
        note=str(item.get("note") or ""),
        modes=modes,
        default_mode=default_mode,
        watchdog=bool(item.get("watchdog", False)),
        interval_s=float(item.get("interval_s", DEFAULT_INTERVAL_S)),
        startup_timeout_s=float(item.get("startup_timeout_s", DEFAULT_STARTUP_TIMEOUT_S)),
        icon=str(item.get("icon") or "").strip(),
        legend=_parse_legend(service_id, item.get("legend"), warnings),
        managed_by_app=str(item.get("managed_by_app") or "").strip(),
    )


def _parse_legend(service_id: str, raw, warnings: list[str]) -> tuple[LegendItem, ...]:
    """图例是可选的展示数据：坏一条只丢那一条并记警告，不让整份清单加载失败。"""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        warnings.append(f"{service_id}: legend 必须是列表，已忽略")
        return ()

    items: list[LegendItem] = []
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            warnings.append(f"{service_id}: legend 第 {index} 项不是映射，已跳过")
            continue
        title = str(item.get("title") or "").strip()
        image = str(item.get("image") or "").strip()
        if not title or not image:
            warnings.append(f"{service_id}: legend 第 {index} 项缺少 title 或 image，已跳过")
            continue
        items.append(LegendItem(title=title, image=image))
    return tuple(items)
