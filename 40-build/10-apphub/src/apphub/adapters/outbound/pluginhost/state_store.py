"""`data/plugins-state.json` 原子读写（+ `.bak` + 指纹冲突 6035）。

状态结构（宿主唯一写者）：
```json
{
  "profile": "bare|standard|ops",
  "plugins": {
    "<id>": {"enabled": bool, "consent_digest": null|str, "pinned": bool,
             "origin": "manual|app|seed", "install_refs": ["<install_id>"]}
  },
  "preferred_providers": {"<service-name>": "<pluginId>"},
  "route_overrides": {"/events": "<pluginId>"}
}
```
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import threading
from pathlib import Path
from typing import Callable

from apphub.application.shared.errors import CODE_PLUGIN_CONFIG_CONFLICT, AppError


def default_state() -> dict:
    return {
        "profile": "",
        "plugins": {},
        "preferred_providers": {},
        "route_overrides": {},
    }


def atomic_write_json(path: Path, payload: dict) -> str:
    """临时文件 → fsync → `.bak` → os.replace；返回写入字节的 sha256 指纹。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    staging = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    with staging.open("wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    if path.is_file():
        try:
            path.with_name(path.name + ".bak").write_bytes(path.read_bytes())
        except OSError:
            pass
    os.replace(staging, path)
    return hashlib.sha256(data).hexdigest()


def file_fingerprint(path: Path) -> str:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return ""


def _normalize(state: dict) -> dict:
    base = default_state()
    if not isinstance(state, dict):
        return base
    base["profile"] = str(state.get("profile") or "")
    plugins = state.get("plugins") if isinstance(state.get("plugins"), dict) else {}
    normalized_plugins: dict[str, dict] = {}
    for plugin_id, raw in plugins.items():
        if not isinstance(raw, dict):
            continue
        refs = raw.get("install_refs")
        normalized_plugins[str(plugin_id)] = {
            "enabled": bool(raw.get("enabled", False)),
            "consent_digest": raw.get("consent_digest") or None,
            "pinned": bool(raw.get("pinned", False)),
            "origin": str(raw.get("origin") or "manual"),
            "install_refs": [str(item) for item in refs] if isinstance(refs, list) else [],
        }
    base["plugins"] = normalized_plugins
    for key in ("preferred_providers", "route_overrides"):
        value = state.get(key) if isinstance(state.get(key), dict) else {}
        base[key] = {str(k): str(v) for k, v in value.items() if isinstance(v, str) and v}
    return base


class PluginsStateStore:
    """线程安全的状态读写；每次 save 都是完整原子的落盘。"""

    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._lock = threading.RLock()
        self._loaded = False
        self._state = default_state()

    @property
    def path(self) -> Path:
        return self._path

    def exists(self) -> bool:
        return self._path.is_file()

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if self._path.is_file():
            try:
                raw = json.loads(self._path.read_text(encoding="utf-8"))
                self._state = _normalize(raw)
            except (OSError, ValueError):
                self._state = default_state()
        else:
            self._state = default_state()

    def reload(self) -> dict:
        with self._lock:
            self._loaded = False
            self._ensure_loaded()
            return copy.deepcopy(self._state)

    def get(self) -> dict:
        with self._lock:
            self._ensure_loaded()
            return copy.deepcopy(self._state)

    def fingerprint(self) -> str:
        return file_fingerprint(self._path)

    def plugin(self, plugin_id: str) -> dict:
        state = self.get()
        return state["plugins"].get(
            plugin_id,
            {
                "enabled": False,
                "consent_digest": None,
                "pinned": False,
                "origin": "manual",
                "install_refs": [],
            },
        )

    def save(self, state: dict, *, expected_fingerprint: str | None = None) -> str:
        with self._lock:
            if expected_fingerprint is not None and expected_fingerprint != self.fingerprint():
                raise AppError(
                    CODE_PLUGIN_CONFIG_CONFLICT,
                    "插件状态文件已被外部修改（指纹不符），已拒绝覆盖",
                    field="plugins-state.json",
                )
            normalized = _normalize(state)
            fingerprint = atomic_write_json(self._path, normalized)
            self._state = normalized
            self._loaded = True
            return fingerprint

    def update(self, mutator: Callable[[dict], None], *, expected_fingerprint: str | None = None) -> dict:
        """在锁内读—改—原子写；mutator 直接修改传入的 state 字典。"""
        with self._lock:
            self._ensure_loaded()
            if expected_fingerprint is not None and expected_fingerprint != self.fingerprint():
                raise AppError(
                    CODE_PLUGIN_CONFIG_CONFLICT,
                    "插件状态文件已被外部修改（指纹不符），已拒绝覆盖",
                    field="plugins-state.json",
                )
            working = copy.deepcopy(self._state)
            mutator(working)
            normalized = _normalize(working)
            atomic_write_json(self._path, normalized)
            self._state = normalized
            return copy.deepcopy(self._state)


__all__ = ["PluginsStateStore", "default_state", "atomic_write_json", "file_fingerprint"]
