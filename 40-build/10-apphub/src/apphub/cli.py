"""apphub 命令行入口（pip 安装后的 `apphub` 命令）。

设计原则：
- 命令行只做「初始化 home、装插件、启停管理、启动服务」这些明确动作；
- 运行期与 HTTP/Web 共用同一套 PluginRuntime / PackageInstaller，不另写一套插件逻辑；
- 本地插件安装支持 zip 或目录，第三方插件必须显式 `--consent` 才激活，避免静默信任。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

import uvicorn

from apphub import __version__
from apphub.adapters.outbound.pluginhost.package_installer import PackageInstaller
from apphub.adapters.outbound.pluginhost.state_store import PluginsStateStore
from apphub.application.shared.errors import AppError
from apphub.host.desktop import local_console_url, schedule_window_launch
from apphub.host.settings import Settings, resolve_home
from apphub.host.shell_app import build_shell_runtime

DEFAULT_TEMPLATE = Path(__file__).resolve().parent / "resources" / "services.yaml"
PROFILES = ("bare", "standard", "ops")


def _print(payload: Any, *, as_json: bool = False) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    if isinstance(payload, str):
        print(payload)
        return
    if isinstance(payload, dict):
        for key, value in payload.items():
            if isinstance(value, (dict, list)):
                print(f"{key}: {json.dumps(value, ensure_ascii=False)}")
            else:
                print(f"{key}: {value}")
        return
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _ensure_home(home: Path, *, reset_config: bool = False) -> dict:
    """创建 home 下的 config/data/logs，并在缺配置时放一份通用模板。"""
    for name in ("config", "data", "logs"):
        (home / name).mkdir(parents=True, exist_ok=True)
    config_path = home / "config" / "services.yaml"
    copied = False
    if (reset_config or not config_path.is_file()) and DEFAULT_TEMPLATE.is_file():
        shutil.copyfile(DEFAULT_TEMPLATE, config_path)
        copied = True
    (home / "data" / "plugins").mkdir(parents=True, exist_ok=True)
    return {"home": str(home), "config": str(config_path), "copied_config": copied}


def _write_profile(home: Path, profile: str) -> None:
    if profile not in PROFILES:
        raise AppError(6027, f"不支持的 profile：{profile}（可选 {', '.join(PROFILES)}）", field="profile")
    store = PluginsStateStore(home / "data" / "plugins-state.json")

    def mutate(state: dict) -> None:
        state["profile"] = profile

    store.update(mutate)


def _cli_runtime(home: Path):
    """构造不启动插件/看门狗的轻量运行时，供安装与管理插件使用。"""
    settings = Settings.for_home(home)
    shell = build_shell_runtime(
        settings=settings,
        config_dir=home / "config",
        data_root=home / "data",
        repo_root=home,
        packages_dir=home / "packages",
        profile="bare",
        start_plugins=False,
        start_mcp=False,
        mount_web=False,
    )
    # 命令行只需要插件运行时本身；返回 ShellRuntime 会让调用方误用 scan_and_plan 等方法。
    return shell.plugin_runtime


def _view_summary(view: dict) -> dict:
    """从 PluginRuntime 视图里抽取 CLI 关心的最小字段，避免把内部大对象全打出来。"""
    consent = view.get("consent") or {}
    return {
        "id": view.get("id"),
        "version": view.get("version"),
        "status": view.get("status"),
        "enabled": view.get("enabled"),
        "origin": view.get("origin"),
        "dirName": view.get("dirName"),
        "error": view.get("error"),
        "consent": (
            {
                "digest": consent.get("digest"),
                "digestShort": consent.get("digestShort"),
                "permissions": consent.get("permissions"),
            }
            if consent
            else None
        ),
    }


def _install_one(runtime, target: Path, *, enable: bool, consent: bool) -> dict:
    if target.is_dir():
        view = runtime.install_package(dir_path=target, enable=enable, auto_enable=enable, origin="manual")
    else:
        view = runtime.install_package(zip_path=target, enable=enable, auto_enable=enable, origin="manual")
    # 第三方插件安装后停在 pending_consent；只有显式 --consent 才写入同意摘要并激活。
    if consent and view.get("status") == "pending_consent":
        digest = (view.get("consent") or {}).get("digest") or ""
        view = runtime.set_consent(view["id"], digest, True)
    return view


def _resolve_package_targets(raw_paths: list[str]) -> list[Path]:
    targets: list[Path] = []
    for raw in raw_paths:
        path = Path(raw).expanduser().resolve()
        if not path.exists():
            raise AppError(6027, f"插件包不存在：{path}", field="path")
        targets.append(path)
    return targets


def _cmd_init(args) -> int:
    home = resolve_home(args.home)
    info = _ensure_home(home, reset_config=bool(args.reset_config))
    if args.profile:
        _write_profile(home, args.profile)
    if args.packages_dir:
        packages_dir = Path(args.packages_dir).expanduser().resolve()
        if not packages_dir.is_dir():
            raise AppError(6027, f"plugins 目录不存在：{packages_dir}", field="packages_dir")
        targets = sorted(
            item
            for item in packages_dir.iterdir()
            if (item.is_dir() and (item / "manifest.json").is_file()) or item.suffix.lower() == ".zip"
        )
        info["installed"] = _install_targets(home, targets, enable=True, consent=False)
    info["profile"] = args.profile or PluginsStateStore(home / "data" / "plugins-state.json").get().get("profile") or "bare"
    _print(info, as_json=args.json)
    return 0


def _install_targets(home: Path, targets: list[Path], *, enable: bool, consent: bool) -> list[dict]:
    if not targets:
        return []
    runtime = _cli_runtime(home)
    try:
        runtime.scan_and_plan()
        results = []
        for target in targets:
            view = _install_one(runtime, target, enable=enable, consent=consent)
            results.append(_view_summary(view))
        return results
    finally:
        runtime.shutdown()


def _cmd_plugin_install(args) -> int:
    home = resolve_home(args.home)
    _ensure_home(home)
    targets = _resolve_package_targets(args.paths)
    results = _install_targets(home, targets, enable=not args.no_enable, consent=bool(args.consent))
    payload = {"ok": True, "home": str(home), "installed": results}
    _print(payload, as_json=args.json)
    # 只要插件目录已落盘并登记就算安装成功；pending_consent / error 留在输出中供用户继续处理。
    return 0


def _cmd_plugin_install_all(args) -> int:
    home = resolve_home(args.home)
    _ensure_home(home)
    root = Path(args.directory).expanduser().resolve()
    if not root.is_dir():
        raise AppError(6027, f"插件目录不存在：{root}", field="directory")
    targets = sorted(
        item
        for item in root.iterdir()
        if (item.is_dir() and (item / "manifest.json").is_file()) or item.suffix.lower() == ".zip"
    )
    if not targets:
        raise AppError(6027, f"目录下没有可安装的插件 zip 或包目录：{root}", field="directory")
    results = _install_targets(home, targets, enable=not args.no_enable, consent=bool(args.consent))
    _print({"ok": True, "home": str(home), "installed": results}, as_json=args.json)
    return 0


def _cmd_plugin_list(args) -> int:
    home = resolve_home(args.home)
    _ensure_home(home)
    installer = PackageInstaller(home / "data" / "plugins")
    state = PluginsStateStore(home / "data" / "plugins-state.json").get()
    plugins_state = state.get("plugins") or {}
    rows: list[dict] = []
    for item in installer.list_installed():
        info = plugins_state.get(item.get("id") or "", {})
        rows.append(
            {
                "id": item.get("id"),
                "version": item.get("version"),
                "dirName": item.get("dir_name"),
                "path": item.get("path"),
                "enabled": bool(info.get("enabled", False)),
                "origin": info.get("origin", "manual"),
                "consented": bool(info.get("consent_digest")),
                "error": item.get("error"),
            }
        )
    payload = {"home": str(home), "profile": state.get("profile") or "bare", "plugins": rows}
    if args.json:
        _print(payload, as_json=True)
    else:
        print(f"home: {home}  profile: {payload['profile']}")
        if not rows:
            print("（尚未安装插件）")
        for row in rows:
            flag = "enabled" if row["enabled"] else "disabled"
            consent = " consented" if row["consented"] else ""
            print(f"- {row['id']}@{row['version']}  {flag}{consent}  {row['dirName']}")
    return 0


def _cmd_plugin_action(args) -> int:
    home = resolve_home(args.home)
    _ensure_home(home)
    runtime = _cli_runtime(home)
    try:
        runtime.scan_and_plan()
        if args.action == "enable":
            view = runtime.enable(args.plugin_id)
            if getattr(args, "consent", False) and view.get("status") == "pending_consent":
                digest = (view.get("consent") or {}).get("digest") or ""
                view = runtime.set_consent(args.plugin_id, digest, True)
            result = _view_summary(view)
        elif args.action == "disable":
            result = _view_summary(runtime.disable(args.plugin_id))
        else:
            result = runtime.uninstall(args.plugin_id, purge_data=bool(getattr(args, "purge_data", False)))
        _print({"ok": True, "home": str(home), "plugin": result} if args.action != "uninstall" else {"ok": True, "home": str(home), "result": result}, as_json=args.json)
        return 0
    finally:
        runtime.shutdown()


def _cmd_serve(args) -> int:
    home = resolve_home(args.home)
    _ensure_home(home)
    # CLI 参数覆盖环境变量，再交给 ConsoleSettingsStore 的统一优先级处理（env > 文件 > 缺省）。
    if args.host:
        os.environ["APPHUB_HOST"] = args.host
    if args.port:
        os.environ["APPHUB_PORT"] = str(args.port)
    if args.token is not None:
        os.environ["APPHUB_TOKEN"] = args.token
    if args.profile:
        if args.profile not in PROFILES:
            raise AppError(6027, f"不支持的 profile：{args.profile}", field="profile")
        os.environ["APPHUB_PROFILE"] = args.profile
    settings = Settings.for_home(
        home,
        profile=args.profile if args.profile is not None else None,
        safe_mode=True if args.safe_mode else None,
    )
    runtime = build_shell_runtime(settings=settings)
    console = runtime.console_settings.get()
    print(f"apphub {__version__}  home={home}  http://{console.bind_host}:{console.bind_port}/")
    if getattr(args, "desktop", False) or getattr(args, "mode", "browser") == "window":
        url = local_console_url(console.bind_host, console.bind_port)
        schedule_window_launch(url, home, wait_port_num=console.bind_port)
    uvicorn.run(runtime.app, host=console.bind_host, port=console.bind_port, log_level="info")
    return 0


def _cmd_version(args) -> int:
    payload = {"version": __version__, "home": str(resolve_home(args.home))}
    _print(payload, as_json=args.json)
    return 0


def _add_home_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--home", default=argparse.SUPPRESS, help="运行时数据根（默认 APPHUB_HOME / 用户数据目录）")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="apphub", description="apphub 应用与服务中枢")
    parser.add_argument("--version", action="version", version=f"apphub {__version__}")
    parser.add_argument("--home", default=None, help="运行时数据根（默认 APPHUB_HOME / 用户数据目录）")
    parser.add_argument(
        "--mode",
        choices=("browser", "window"),
        default="browser",
        help="不带子命令时的启动方式：browser（默认）或 window（Edge/Chrome 应用窗口）",
    )
    parser.add_argument("--desktop", action="store_true", help="不带子命令时等价于 --mode window")
    sub = parser.add_subparsers(dest="command")

    p_serve = sub.add_parser("serve", help="启动控制台 HTTP 服务")
    _add_home_arg(p_serve)
    p_serve.add_argument("--host", default="", help="监听地址（覆盖配置）")
    p_serve.add_argument("--port", type=int, default=None, help="监听端口（覆盖配置）")
    p_serve.add_argument("--token", default=None, help="访问令牌（覆盖配置）")
    p_serve.add_argument("--profile", default=None, choices=PROFILES, help="插件 profile")
    p_serve.add_argument("--safe-mode", action="store_true", help="安全模式：跳过插件 Python 执行")
    p_serve.add_argument(
        "--mode",
        choices=("browser", "window"),
        default=argparse.SUPPRESS,
        help="打开方式：browser=普通网页（默认），window=Edge/Chrome 桌面窗口",
    )
    p_serve.add_argument("--desktop", action="store_true", default=argparse.SUPPRESS, help="等价于 --mode window")
    p_serve.set_defaults(func=_cmd_serve)

    p_init = sub.add_parser("init", help="初始化运行时 home 与默认配置")
    _add_home_arg(p_init)
    p_init.add_argument("--profile", default=None, choices=PROFILES, help="设置 profile（缺省保留已存值，新建为 bare）")
    p_init.add_argument("--packages-dir", default="", help="可选：安装该目录下所有插件 zip/目录")
    p_init.add_argument("--reset-config", action="store_true", help="用默认模板覆盖已有 services.yaml")
    p_init.add_argument("--json", action="store_true")
    p_init.set_defaults(func=_cmd_init)

    p_plugin = sub.add_parser("plugin", help="插件安装与管理")
    p_plugin.add_argument("--home", default=argparse.SUPPRESS, help="运行时数据根")
    plugin_sub = p_plugin.add_subparsers(dest="plugin_action", required=True)

    p_install = plugin_sub.add_parser("install", help="安装一个或多个插件 zip/目录")
    _add_home_arg(p_install)
    p_install.add_argument("paths", nargs="+")
    p_install.add_argument("--no-enable", action="store_true", help="安装后不启用")
    p_install.add_argument("--consent", action="store_true", help="确认第三方插件摘要与权限并启用")
    p_install.add_argument("--json", action="store_true")
    p_install.set_defaults(func=_cmd_plugin_install)

    p_install_all = plugin_sub.add_parser("install-all", help="安装目录下所有插件 zip/包目录")
    _add_home_arg(p_install_all)
    p_install_all.add_argument("directory")
    p_install_all.add_argument("--no-enable", action="store_true")
    p_install_all.add_argument("--consent", action="store_true")
    p_install_all.add_argument("--json", action="store_true")
    p_install_all.set_defaults(func=_cmd_plugin_install_all)

    p_list = plugin_sub.add_parser("list", help="列出已安装插件")
    _add_home_arg(p_list)
    p_list.add_argument("--json", action="store_true")
    p_list.set_defaults(func=_cmd_plugin_list)

    p_enable = plugin_sub.add_parser("enable", help="启用插件")
    _add_home_arg(p_enable)
    p_enable.add_argument("plugin_id")
    p_enable.add_argument("--consent", action="store_true")
    p_enable.add_argument("--json", action="store_true")
    p_enable.set_defaults(func=_cmd_plugin_action, action="enable")

    p_disable = plugin_sub.add_parser("disable", help="禁用插件")
    _add_home_arg(p_disable)
    p_disable.add_argument("plugin_id")
    p_disable.add_argument("--json", action="store_true")
    p_disable.set_defaults(func=_cmd_plugin_action, action="disable")

    p_uninstall = plugin_sub.add_parser("uninstall", help="卸载插件")
    _add_home_arg(p_uninstall)
    p_uninstall.add_argument("plugin_id")
    p_uninstall.add_argument("--purge-data", action="store_true")
    p_uninstall.add_argument("--json", action="store_true")
    p_uninstall.set_defaults(func=_cmd_plugin_action, action="uninstall")

    p_version = sub.add_parser("version", help="显示版本与默认 home")
    _add_home_arg(p_version)
    p_version.add_argument("--json", action="store_true")
    p_version.set_defaults(func=_cmd_version)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        # 允许最简单的一行启动：`apphub --mode window` / `apphub --desktop`。
        if args.desktop or args.mode == "window":
            return _cmd_serve(
                argparse.Namespace(
                    home=args.home,
                    host="",
                    port=None,
                    token=None,
                    profile=None,
                    safe_mode=False,
                    mode="window" if args.desktop else args.mode,
                    desktop=bool(args.desktop),
                )
            )
        parser.print_help()
        return 0
    # 全局 --home 与子命令 --home 共用：子命令没给时沿用根参数。
    if not hasattr(args, "home") or args.home is None:
        args.home = None
    try:
        return int(args.func(args) or 0)
    except AppError as exc:
        print(f"apphub: [{exc.code}] {exc.message}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
