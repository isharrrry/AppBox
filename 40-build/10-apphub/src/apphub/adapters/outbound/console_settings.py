"""壳自身的宿主设置：访问令牌、监听地址、端口（`config/console-settings.json`）。

插件化之后 `console-settings.json` 最终**只由壳写** `token`、`bind_host`、`bind_port` 三个键
（§4.7）；品牌/服务标签等旧键留在文件里作为回滚保险，不删不改（保存时原样保留未知键）。
优先级仍是 环境变量 > 落盘文件 > 内置缺省：
- `APPHUB_TOKEN`（兼容 `DEPLOYHUB_TOKEN`）
- `APPHUB_HOST` / `APPHUB_PORT`
"""

from __future__ import annotations

import json
import secrets
import threading
from dataclasses import dataclass, replace
from pathlib import Path

from apphub.env_compat import get_env

ENV_TOKEN = "APPHUB_TOKEN"
ENV_HOST = "APPHUB_HOST"
ENV_PORT = "APPHUB_PORT"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 5100
MIN_TOKEN_LEN = 4
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


@dataclass(frozen=True)
class ConsoleSettings:
    """壳进程的可配置项（只含宿主三键）。"""

    token: str = ""
    bind_host: str = DEFAULT_HOST
    bind_port: int = DEFAULT_PORT

    def validate(self) -> None:
        if self.token and self.token.strip() != self.token:
            raise ValueError("访问令牌首尾不能有空白字符（会被 HTTP 头裁掉，导致登不进去）")
        if self.token and not self.token.strip():
            raise ValueError("访问令牌不能全是空白字符（留空表示免鉴权）")
        if self.token and len(self.token) < MIN_TOKEN_LEN:
            raise ValueError(f"访问令牌至少 {MIN_TOKEN_LEN} 位（留空表示免鉴权）")
        if not self.bind_host.strip():
            raise ValueError("绑定地址不能为空")
        if not (1 <= self.bind_port <= 65535):
            raise ValueError(f"端口越界：{self.bind_port}（允许 1..65535）")
        if not self.token and not self.is_loopback:
            raise ValueError(
                f"绑定到 {self.bind_host} 时必须设置访问令牌；只给本机用请绑定 127.0.0.1"
            )

    @property
    def is_loopback(self) -> bool:
        return self.bind_host.strip() in LOOPBACK_HOSTS

    def to_dict(self, *, reveal: bool = False) -> dict:
        return {
            "token_set": bool(self.token),
            "token_hint": self.token if reveal else _mask(self.token),
            "bind_host": self.bind_host,
            "bind_port": self.bind_port,
            "loopback_only": self.is_loopback,
        }


def _mask(token: str) -> str:
    if not token:
        return ""
    if len(token) <= 3:
        return "*" * len(token)
    return token[:2] + "*" * (len(token) - 2)


class ConsoleSettingsStore:
    """可变宿主设置 + 落盘；读写都在锁内，HTTP 与启动流程共用一份。"""

    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._lock = threading.Lock()
        self._extras: dict = {}
        self._settings = self._load()

    def get(self) -> ConsoleSettings:
        with self._lock:
            return replace(self._settings)

    def update(self, patch: dict) -> ConsoleSettings:
        """按字段覆盖；非法值抛 `ValueError`（HTTP 层转 6010），不半更新。

        `token` 三态：键缺省或 `None` = 不动；空串 = 清掉令牌恢复免鉴权；非空 = 设成新令牌。
        """
        with self._lock:
            current = self._settings
            token_value = patch.get("token", current.token)
            if token_value is None:
                token_value = current.token
            merged = replace(
                current,
                token=_coerce_token(token_value),
                bind_host=str(patch.get("bind_host", current.bind_host)).strip(),
                bind_port=int(patch.get("bind_port", current.bind_port)),
            )
            merged.validate()
            self._settings = merged
            self._save()
            return replace(merged)

    def verify(self, token: str) -> bool:
        with self._lock:
            expected = self._settings.token.strip()
        if not expected:
            return True
        return secrets.compare_digest((token or "").strip(), expected)

    @property
    def enabled(self) -> bool:
        with self._lock:
            return bool(self._settings.token)

    def _load(self) -> ConsoleSettings:
        raw: dict = {}
        if self._path.is_file():
            try:
                loaded = json.loads(self._path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    raw = loaded
            except (OSError, ValueError, TypeError):
                raw = {}
        # 旧键（app_title / port_labels / ...）保留在内存里，保存时原样写回，供回退旧单体使用。
        self._extras = {k: v for k, v in raw.items() if k not in ("token", "bind_host", "bind_port")}
        settings = ConsoleSettings()
        if "token" in raw:
            settings = replace(settings, token=_coerce_token(raw.get("token")))
        if "bind_host" in raw and isinstance(raw.get("bind_host"), str):
            settings = replace(settings, bind_host=raw["bind_host"].strip() or DEFAULT_HOST)
        if "bind_port" in raw:
            try:
                settings = replace(settings, bind_port=int(raw["bind_port"]))
            except (TypeError, ValueError):
                settings = replace(settings, bind_port=DEFAULT_PORT)
        env_token = get_env("TOKEN", "")
        if env_token:
            settings = replace(settings, token=env_token)
        env_host = get_env("HOST", "")
        if env_host:
            settings = replace(settings, bind_host=env_host)
        env_port = get_env("PORT", "")
        if env_port:
            try:
                settings = replace(settings, bind_port=int(env_port))
            except ValueError:
                pass
        try:
            settings.validate()
        except ValueError:
            settings = replace(settings, bind_host=DEFAULT_HOST)
        return settings

    def _save(self) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            payload = dict(self._extras)
            payload.update(
                {
                    "token": self._settings.token,
                    "bind_host": self._settings.bind_host,
                    "bind_port": self._settings.bind_port,
                }
            )
            self._path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            # 落盘失败不影响本次生效（内存里已是新值），下次启动回到旧值。
            pass


def _coerce_token(value) -> str:
    if value is None:
        return ""
    return str(value)


__all__ = [
    "ConsoleSettings",
    "ConsoleSettingsStore",
    "ENV_TOKEN",
    "ENV_HOST",
    "ENV_PORT",
    "DEFAULT_HOST",
    "DEFAULT_PORT",
    "LOOPBACK_HOSTS",
    "MIN_TOKEN_LEN",
]
