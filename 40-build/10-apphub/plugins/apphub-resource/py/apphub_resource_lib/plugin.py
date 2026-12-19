"""资源监控插件入口：绑定 `/api/resource` 槽位，daemon 阶段启动上报线程。

配置仍落 `config/resource-report.json`（原格式；令牌优先级：环境变量 >
落盘文件 > 默认值）。文件不存在时，首次激活会从 `config/services.yaml` 的
`resource_report:` 段读一次默认值——口径与旧 `ConsoleConfig.resource_report`
完全一致，缺段/缺文件/配置非法都回退 `ResourceReportConfig()` 默认值。
"""

from pathlib import Path

from apphub.plugin_sdk import (
    SERVICE_SERVICE_SUMMARY,
    ResourceReportConfig,
    load_yaml,
)

from .http import build_router
from .telemetry import probe as probe_module
from .telemetry.probe import snapshot as probe_snapshot
from .telemetry.reporter import ResourceReporter
from .telemetry.settings import ResourceSettings


def _load_defaults(config_dir: Path) -> ResourceReportConfig:
    """从 `config/services.yaml` 的 `resource_report:` 段读旧口径默认值。

    与旧 `_parse_resource_report` 一致：
    - 缺文件 / 缺段 / 段不是映射 → `ResourceReportConfig()`（默认关闭）；
    - 字段逐个按旧默认值补齐，`validate()` 失败则整段回退默认值并关闭上报
      （上报是旁路，不能因为这一段写错就让控制台起不来）。
    """
    yaml_path = config_dir / "services.yaml"
    if not yaml_path.is_file():
        return ResourceReportConfig()
    try:
        raw = load_yaml(yaml_path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - YAML 语法错误同样按缺段处理，不影响插件激活
        return ResourceReportConfig()
    if not isinstance(raw, dict):
        return ResourceReportConfig()
    section = raw.get("resource_report")
    if section is None:
        return ResourceReportConfig()
    if not isinstance(section, dict):
        return ResourceReportConfig()

    base = ResourceReportConfig()
    try:
        config = ResourceReportConfig(
            enabled=bool(section.get("enabled", False)),
            url=str(section.get("url") or base.url).strip(),
            token=str(section.get("token") or ""),
            node_id=str(section.get("node_id") or "").strip(),
            role=str(section.get("role") or base.role).strip(),
            interval_s=float(section.get("interval_s", base.interval_s)),
            include_services=bool(section.get("include_services", True)),
        )
        config.validate()
    except (TypeError, ValueError):
        return ResourceReportConfig()
    return config


def register(ctx):
    """插件激活入口：绑路由、登记 daemon 阶段启动与幂等 dispose。"""
    config_dir = Path(ctx.host_paths["config_dir"])
    repo_root = Path(ctx.host_paths["repo_root"])
    settings_path = config_dir / "resource-report.json"

    defaults = _load_defaults(config_dir)
    resource_settings = ResourceSettings(settings_path, defaults)
    if not settings_path.is_file():
        # 首次激活：把 services.yaml / 内置默认值落盘一次（Task 4.1「读一次默认落盘」）；
        # 之后永远以文件为准，界面 PUT 改配置不再回看清单。
        try:
            resource_settings.update({})
            ctx.log("info", f"已从清单默认值初始化资源上报配置：{settings_path}")
        except Exception:  # noqa: BLE001 - 落盘失败不拦插件激活，沿用内存默认值
            ctx.log("warning", f"资源上报默认配置落盘失败（沿用内存默认值）：{settings_path}")

    def extensions() -> list[dict]:
        """服务摘要由 `apphub-services` 插件提供；未启用时按无条目处理，不报错。"""
        provider = ctx.get_service(SERVICE_SERVICE_SUMMARY)
        return provider.extensions() if provider is not None else []

    resource_reporter = ResourceReporter(
        settings=resource_settings,
        probe=lambda: probe_snapshot(repo_root),
        extensions=extensions,
    )

    # 官方槽前缀：router 内写相对路径，壳统一挂到 /api/resource。
    ctx.register_router(
        build_router(resource_settings, resource_reporter),
        prefix="/api/resource",
    )
    # 上报线程只在 daemon 阶段启动：recover/reconcile 期间不发任何网络请求。
    ctx.on_phase("daemon", resource_reporter.start)
    # GPU 利用率后台采样（每秒一次、近 10 秒滚动窗口）：只在检测到 nvidia-smi 时真正启动。
    ctx.on_phase("daemon", probe_module.start_gpu_util_sampler)

    def dispose() -> None:
        """停上报线程与 GPU 利用率采样；两者幂等，重复调用都不会抛错。"""
        resource_reporter.stop()
        probe_module.stop_gpu_util_sampler()

    ctx.on_dispose(dispose)
    ctx.log("info", f"资源监控插件已注册：配置 {settings_path}")
    return dispose


__all__ = ["register"]
