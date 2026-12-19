"""资源上报的运行时配置：清单给默认值，界面改了落盘覆盖。

落盘文件缺省 `config/resource-report.json`，**不入库**：它含本机名、地址与令牌，
属本机运行配置。令牌的优先级是环境变量 > 落盘文件 > 清单，方便在部署机上
用 `APPHUB_RESOURCE_TOKEN`（兼容旧名 `DEPLOYHUB_RESOURCE_TOKEN`）注入而不写进任何文件。
"""

import json
import threading
from dataclasses import replace
from pathlib import Path

from apphub.plugin_sdk import ResourceReportConfig, get_env

ENV_RESOURCE_TOKEN = "APPHUB_RESOURCE_TOKEN"


class ResourceSettings:
    """可变配置 + 落盘；读写都在锁内，界面与上报线程共用一份。

    内存里保留两份视角：
    - `_persisted`：来自 `services.yaml`/落盘文件/界面 PUT 的值，**唯一会写回文件的那份**；
    - 环境变量 `APPHUB_RESOURCE_TOKEN` 只在 `get()`/`update()` 返回时覆盖 `token`，
      不进入 `_persisted`，因此首次落盘或界面改其它字段都不会把注入令牌抄进文件。
    """

    def __init__(self, path: Path, defaults: ResourceReportConfig) -> None:
        self._path = Path(path)
        self._lock = threading.Lock()
        self._env_token = get_env("RESOURCE_TOKEN", "")
        self._persisted = self._load(defaults)

    def _effective_locked(self) -> ResourceReportConfig:
        """生效值 = 落盘/清单值 + 环境变量令牌覆盖（不落盘）。"""
        if self._env_token:
            return replace(self._persisted, token=self._env_token)
        return replace(self._persisted)

    def get(self) -> ResourceReportConfig:
        with self._lock:
            return self._effective_locked()

    def update(self, patch: dict) -> ResourceReportConfig:
        """按字段覆盖；非法值抛 `ValueError`（HTTP 层转 6010），不半更新。"""
        with self._lock:
            # 在「落盘值」上合并：patch 没给 token 时保留已落盘的令牌，
            # 绝不能拿环境变量覆盖后的生效值当底稿，否则一保存就把 env 令牌写进文件。
            current = self._persisted
            raw_token = patch.get("token")
            token = current.token if raw_token is None else str(raw_token)
            merged = replace(
                current,
                enabled=bool(patch.get("enabled", current.enabled)),
                url=str(patch.get("url", current.url)).strip(),
                token=token,
                node_id=str(patch.get("node_id", current.node_id)).strip(),
                role=str(patch.get("role", current.role)).strip(),
                interval_s=float(patch.get("interval_s", current.interval_s)),
                include_services=bool(patch.get("include_services", current.include_services)),
            )
            merged.validate()
            self._persisted = merged
            self._save()
            return self._effective_locked()

    # ------------------------------------------------------------ 内部

    def _load(self, defaults: ResourceReportConfig) -> ResourceReportConfig:
        config = replace(defaults)
        if self._path.is_file():
            try:
                raw = json.loads(self._path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    # 顶层不是对象（例如手改成 `[]`）：按坏文件处理，回退清单默认值。
                    raise TypeError("resource-report.json 顶层必须是对象")
                config = replace(
                    config,
                    enabled=bool(raw.get("enabled", config.enabled)),
                    url=str(raw.get("url", config.url)),
                    token=str(raw.get("token", config.token)),
                    node_id=str(raw.get("node_id", config.node_id)),
                    role=str(raw.get("role", config.role)),
                    interval_s=float(raw.get("interval_s", config.interval_s)),
                    include_services=bool(raw.get("include_services", config.include_services)),
                )
            except (OSError, ValueError, TypeError):
                # 坏了就用清单默认值：不要让一个手改坏的 json 让控制台起不来。
                pass
        return config

    def _save(self) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(
                json.dumps(
                    {
                        "enabled": self._persisted.enabled,
                        "url": self._persisted.url,
                        "token": self._persisted.token,
                        "node_id": self._persisted.node_id,
                        "role": self._persisted.role,
                        "interval_s": self._persisted.interval_s,
                        "include_services": self._persisted.include_services,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except OSError:
            # 落盘失败不影响本次生效（内存里已经是新值），下次启动会回到旧值。
            pass
