"""本机凭证存储：源令牌、资源服务分享凭证统一落 `config/credentials.json`。

只在本机使用，文件名带 `.gitignore` 保护；接口只回显掩码，日志与 API 出参不出现明文。
实现保持轻量（JSON + 原子写），不引入系统钥匙串依赖，跨 Windows/Linux 一致。
"""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
from pathlib import Path


def mask_token(token: str) -> str:
    """只回显尾 4 位，长度不足时全遮。"""
    text = str(token or "")
    if not text:
        return ""
    if len(text) <= 4:
        return "*" * len(text)
    return "****" + text[-4:]


class Credentials:
    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._lock = threading.Lock()

    def _load(self) -> dict[str, str]:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(raw, dict):
            return {}
        return {str(k): str(v) for k, v in raw.items() if isinstance(k, str) and isinstance(v, str)}

    def _save(self, values: dict[str, str]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        # 唯一暂存名 + Windows 上 os.replace 偶发被索引器/杀软短暂占用（WinError 5/32）时退避重试
        staging = self._path.with_name(f"{self._path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        staging.write_text(json.dumps(values, ensure_ascii=False, indent=2), encoding="utf-8")
        last_error: OSError | None = None
        for index in range(6):
            try:
                os.replace(staging, self._path)
                return
            except OSError as exc:
                last_error = exc
                if index + 1 < 6:
                    time.sleep(0.05 * (index + 1))
        assert last_error is not None
        raise last_error

    def get(self, ref: str) -> str:
        with self._lock:
            return self._load().get(ref, "")

    def set(self, ref: str, value: str) -> None:
        with self._lock:
            values = self._load()
            if value:
                values[ref] = value
            else:
                values.pop(ref, None)
            self._save(values)

    def delete(self, ref: str) -> None:
        self.set(ref, "")

    def new_ref(self, prefix: str = "cred") -> str:
        return f"{prefix}-{secrets.token_hex(8)}"
