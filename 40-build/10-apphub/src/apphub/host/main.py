"""启动入口。

    python -m apphub.host.main                        # 缺省 127.0.0.1:5100
    APPHUB_PORT=5100 python -m apphub.host.main
    APPHUB_HOST=0.0.0.0 APPHUB_TOKEN=*** python -m apphub.host.main

旧名 `DEPLOYHUB_*` 环境变量与 `python -m apphub.host.main` 在过渡期仍被兼容。

监听地址与令牌都从 `config/console-settings.json` 读，环境变量优先；
界面上的设置页改的就是那份文件（地址改动要重启才生效）。

被管理条目自身的日志在 `logs/<条目>-<方式>-<日期>.log`，控制台进程自己的日志走 stdout。
"""

import argparse
from dataclasses import replace

import uvicorn

from apphub.host.desktop import local_console_url, schedule_window_launch
from apphub.host.app_factory import build_runtime
from apphub.host.settings import Settings, resolve_home


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """解析宿主启动参数；`parse_known_args` 兼容 uvicorn/外部脚本追加的未知参数。"""
    parser = argparse.ArgumentParser(prog="apphub", description="apphub 部署中枢")
    parser.add_argument(
        "--safe-mode",
        action="store_true",
        help="安全模式：不执行任何插件 Python，只起壳与插件管理页",
    )
    parser.add_argument(
        "--mode",
        choices=("browser", "window"),
        default="browser",
        help="打开方式：browser=普通网页（默认），window=Edge/Chrome 桌面窗口",
    )
    parser.add_argument(
        "--desktop",
        action="store_true",
        help="等价于 --mode window",
    )
    args, _unknown = parser.parse_known_args(argv)
    return args


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    settings = Settings.from_env()
    # 命令行 --safe-mode 与 APPHUB_SAFE_MODE=1 取或；Settings 是冻结 dataclass，用 replace 改
    if args.safe_mode:
        settings = replace(settings, safe_mode=True)
    runtime = build_runtime(settings=settings)
    console = runtime.console_settings.get()
    if args.desktop or args.mode == "window":
        url = local_console_url(console.bind_host, console.bind_port)
        # 监听地址可能是 0.0.0.0；窗口始终通过本机回环访问。
        schedule_window_launch(url, resolve_home(), wait_port_num=console.bind_port)
    uvicorn.run(
        runtime.app,
        host=console.bind_host,
        port=console.bind_port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
