"""宿主配置：监听地址、清单路径、轮询周期一律读环境变量。

缺省值只保证「本机能起控制台」，不代表任何部署取值。
"""

import os
from dataclasses import dataclass, field, replace
from pathlib import Path

from apphub.env_compat import get_env

# 首选名保留给文档/启动脚本引用；读取一律走 get_env（APPHUB_* 优先，回退 DEPLOYHUB_*）。
ENV_HOST = "APPHUB_HOST"
ENV_PORT = "APPHUB_PORT"
ENV_CONFIG = "APPHUB_CONFIG"
ENV_REPO = "APPHUB_REPO"
ENV_TICK = "APPHUB_TICK_S"
ENV_LOG_DIR = "APPHUB_LOG_DIR"
ENV_PROFILE = "APPHUB_PROFILE"
ENV_SAFE_MODE = "APPHUB_SAFE_MODE"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 5100
ENV_HOME = "APPHUB_HOME"

# 源码形态：<app-root>/src/apphub/host/settings.py → parents[3] = <app-root>。
# wheel 安装后这里会变成 site-packages 附近，因此运行时 home 必须与源码根分开判断。
SOURCE_ROOT = Path(__file__).resolve().parents[3]


def _is_source_tree(root: Path) -> bool:
    return (root / "pyproject.toml").is_file() and (root / "src" / "apphub").is_dir()


def _platform_data_home() -> Path:
    """pip 安装后没有源码目录时的默认数据根：Windows 用 APPDATA，其余用 XDG_DATA_HOME。"""
    if os.name == "nt":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "apphub"
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "apphub"


def resolve_home(explicit: str | os.PathLike | None = None) -> Path:
    """解析运行时 home（放 config/data/logs 的根）。

    优先级：显式参数 > `APPHUB_HOME` > 源码树根 > 平台用户数据目录。
    源码 checkout 下默认仍落在 app 工程根，保持开发/测试与既有目录习惯一致；
    wheel 安装后不会把配置写进 site-packages。
    """
    if explicit:
        return Path(explicit).expanduser().resolve()
    env_home = get_env("HOME", "")
    if env_home:
        return Path(env_home).expanduser().resolve()
    if _is_source_tree(SOURCE_ROOT):
        return SOURCE_ROOT
    return _platform_data_home().resolve()


# 兼容旧 import：源码树里仍是 app 工程根；pip 安装形态回退到用户数据目录。
DEFAULT_ROOT = resolve_home()


@dataclass(frozen=True)
class Settings:
    """控制台进程的启动参数。"""

    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    config_path: Path = field(default_factory=lambda: resolve_home() / "config" / "services.yaml")
    log_dir: Path = field(default_factory=lambda: resolve_home() / "logs")
    # 仓库根：缺省由清单加载器反推，显式给了就以它为准。
    repo_root: Path | None = None
    # 覆盖清单里的 tick_interval_s；None 表示用清单值。
    tick_interval_s: float | None = None
    # 是否启动后台看门狗线程：单测里关掉，手动调 /api/tick。
    watchdog: bool = True
    # 插件 profile（bare/standard/ops）；空串表示交给 PluginRuntime 按 state.profile 解析。
    profile: str = ""
    # 安全模式：跳过一切插件 Python 执行（--safe-mode 或 APPHUB_SAFE_MODE=1）。
    safe_mode: bool = False

    @classmethod
    def from_env(cls) -> "Settings":
        tick = get_env("TICK_S", "")
        repo = get_env("REPO", "")
        home = resolve_home()
        return cls(
            host=get_env("HOST", DEFAULT_HOST),
            port=int(get_env("PORT", str(DEFAULT_PORT))),
            config_path=Path(get_env("CONFIG", "") or (home / "config" / "services.yaml")),
            log_dir=Path(get_env("LOG_DIR", "") or (home / "logs")),
            repo_root=Path(repo).resolve() if repo else None,
            tick_interval_s=float(tick) if tick else None,
            watchdog=get_env("WATCHDOG", "1") not in ("0", "false", "False"),
            profile=get_env("PROFILE", "").strip(),
            # 与 main.py --safe-mode 同口径：1/true/yes/on 视为开启
            safe_mode=get_env("SAFE_MODE", "").strip().lower() in ("1", "true", "yes", "on"),
        )

    @classmethod
    def for_home(
        cls,
        home: str | os.PathLike | None = None,
        *,
        profile: str | None = None,
        safe_mode: bool | None = None,
    ) -> "Settings":
        """按指定 home 构造配置；命令行 `--home` 与库调用统一走这里。"""
        base = cls.from_env()
        resolved = resolve_home(home)
        return replace(
            base,
            config_path=resolved / "config" / "services.yaml",
            log_dir=resolved / "logs",
            profile=profile if profile is not None else base.profile,
            safe_mode=base.safe_mode if safe_mode is None else bool(safe_mode),
        )
