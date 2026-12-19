"""发布 / 资源服务 / 分享凭证的数据模型与视图转换。

字段名以《API契约》§4 为准：`PublishedView`、`ShareView` 一旦发布就是前端契约，
新增只能追加。这里同时提供资源服务（独立端口）使用的 `ResourceError`：它携带
HTTP 状态码与简短错误码，由入站适配器转成 JSON 响应，不混用控制台的业务 envelope。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

DEFAULT_BIND_HOST = "0.0.0.0"
DEFAULT_BIND_PORT = 7500


class ResourceError(Exception):
    """资源服务请求失败：携带 HTTP 状态与机器可读错误码。"""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = int(status)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ResourceServerSettings:
    """`resource_server_settings` 单行设置。"""

    enabled: bool = False
    bind_host: str = DEFAULT_BIND_HOST
    bind_port: int = DEFAULT_BIND_PORT
    allow_upload: bool = False
    # 分享给别人时使用的对外地址（如 http://192.0.2.10:7575）；为空则按监听地址推导。
    public_url: str = ""
    updated_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": bool(self.enabled),
            "bind_host": self.bind_host,
            "bind_port": int(self.bind_port),
            "allow_upload": bool(self.allow_upload),
            "public_url": str(self.public_url or ""),
        }

    @classmethod
    def from_row(cls, row: dict | None) -> "ResourceServerSettings":
        if not row:
            return cls()
        return cls(
            enabled=bool(row.get("enabled")),
            bind_host=str(row.get("bind_host") or DEFAULT_BIND_HOST),
            # 0 是合法取值（让系统随机分配端口），不能用 `or` 回退成默认端口
            bind_port=(
                int(row["bind_port"])
                if row.get("bind_port") is not None
                else DEFAULT_BIND_PORT
            ),
            allow_upload=bool(row.get("allow_upload")),
            public_url=str(row.get("public_url") or ""),
            updated_at=row.get("updated_at"),
        )


def parse_manifest_json(raw: str | None) -> dict[str, Any]:
    """解析 `published.manifest_json`，坏内容按空字典处理（列表仍可展示）。"""
    text = str(raw or "").strip()
    if not text:
        return {}
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


@dataclass(frozen=True)
class PublishedItem:
    """一条发布记录（`published` 表的一行）。"""

    id: str
    install_id: str
    name: str
    version: str
    category: str
    description: str
    entry: str
    digest: str
    size_bytes: int
    filename: str
    manifest_json: str
    visible: bool
    created_at: float
    deleted_at: float | None = None

    @property
    def meta(self) -> dict[str, Any]:
        return parse_manifest_json(self.manifest_json)

    @property
    def app_key(self) -> str:
        meta = self.meta
        return str(meta.get("app_key") or meta.get("app_id") or "")

    def to_view(self) -> dict[str, Any]:
        """PublishedView（契约字段，顺序固定）。"""
        return {
            "id": self.id,
            "install_id": self.install_id,
            "name": self.name,
            "version": self.version,
            "category": self.category,
            "description": self.description,
            "entry": self.entry,
            "digest": self.digest,
            "size_bytes": int(self.size_bytes),
            "filename": self.filename,
            "visible": bool(self.visible),
            "created_at": self.created_at,
            "deleted_at": self.deleted_at,
        }

    @classmethod
    def from_row(cls, row: dict) -> "PublishedItem":
        return cls(
            id=str(row.get("id") or ""),
            install_id=str(row.get("install_id") or ""),
            name=str(row.get("name") or ""),
            version=str(row.get("version") or ""),
            category=str(row.get("category") or ""),
            description=str(row.get("description") or ""),
            entry=str(row.get("entry") or ""),
            digest=str(row.get("digest") or ""),
            size_bytes=int(row.get("size_bytes") or 0),
            filename=str(row.get("filename") or ""),
            manifest_json=str(row.get("manifest_json") or "{}"),
            visible=bool(row.get("visible")),
            created_at=float(row.get("created_at") or 0.0),
            deleted_at=(
                float(row["deleted_at"]) if row.get("deleted_at") is not None else None
            ),
        )


@dataclass(frozen=True)
class Share:
    """一条分享凭证（`shares` 表的一行）。明文 token 只在创建当次返回，不落库。"""

    id: str
    label: str
    token_hash: str
    token_prefix: str
    permission: str
    scopes: tuple[str, ...]
    expires_at: float | None
    revoked_at: float | None
    created_at: float

    def is_active(self, now: float) -> bool:
        if self.revoked_at is not None:
            return False
        if self.expires_at is not None and self.expires_at <= now:
            return False
        return True

    def allows_app(self, app_key: str) -> bool:
        """scopes 为空表示不限制 app_key。"""
        if not self.scopes:
            return True
        return str(app_key or "") in self.scopes

    def to_view(self) -> dict[str, Any]:
        """ShareView（不含 token_hash，更不含明文 token）。"""
        return {
            "id": self.id,
            "label": self.label,
            "permission": self.permission,
            "scopes": list(self.scopes),
            "token_prefix": self.token_prefix,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "revoked_at": self.revoked_at,
        }

    @classmethod
    def from_row(cls, row: dict) -> "Share":
        scopes_raw = row.get("scopes_json") or "[]"
        try:
            scopes_parsed = json.loads(scopes_raw)
        except (TypeError, ValueError):
            scopes_parsed = []
        if not isinstance(scopes_parsed, list):
            scopes_parsed = []
        return cls(
            id=str(row.get("id") or ""),
            label=str(row.get("label") or ""),
            token_hash=str(row.get("token_hash") or ""),
            token_prefix=str(row.get("token_prefix") or ""),
            permission=str(row.get("permission") or "read"),
            scopes=tuple(str(item) for item in scopes_parsed if str(item).strip()),
            expires_at=(
                float(row["expires_at"]) if row.get("expires_at") is not None else None
            ),
            revoked_at=(
                float(row["revoked_at"]) if row.get("revoked_at") is not None else None
            ),
            created_at=float(row.get("created_at") or 0.0),
        )
