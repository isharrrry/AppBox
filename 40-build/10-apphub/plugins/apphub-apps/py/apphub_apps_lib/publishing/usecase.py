"""发布用例：发布快照、资源服务设置与独立监听、分享凭证、推送到资源源。

职责边界：
- 快照内容寻址（`data/published/<digest>.zip`），重复发布同一内容幂等；
- 资源服务生命周期的唯一管理者：`start()` / `stop()` / `reload()`；
  端口冲突时报错并保持原设置与原监听状态；
- 资源服务请求的鉴权、scopes、可见性、上传冲突规则全部在这里判；
  `adapters/inbound/repository_http/server.py` 只做 HTTP 传输与状态码映射；
- 推送使用标准库 `urllib.request`：native 源走 `/v1/uploads`（Bearer 写令牌 +
  `X-App-Meta`），旧 appbox 源只在非公开且配置写令牌时尝试 `/uploadfile`，
  令牌绝不放进 URL 查询串。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable

from apphub_apps_lib.publishing import archive as package_io
from apphub_apps_lib.publishing.model import (
    PublishedItem,
    ResourceError,
    ResourceServerSettings,
    Share,
)
from apphub_apps_lib.publishing.resource_http import RepositoryHttpServer
from apphub_apps_lib.publishing.storage import PublishingStore
from apphub_apps_lib.outbound.safe_http import open_safe_url
from apphub_apps_lib.dingtalk.appitem import (
    build_appitem_yaml,
    ensure_single_appitem_document,
    human_size,
    parse_appitem_raw,
)
from apphub_apps_lib.dingtalk.space import is_wiki_space_type, normalize_space_type
from apphub.application.shared.errors import (
    CODE_APP_INVALID,
    CODE_APP_NOT_FOUND,
    CODE_BAD_REQUEST,
    CODE_NOT_FOUND,
    CODE_PUBLISH_FAILED,
    CODE_REPO_AUTH,
    CODE_REPO_LOCKED,
    CODE_RESOURCE_OFF,
    AppError,
)
from apphub.application.shared.urls import ascii_http_url
from apphub.plugin_sdk import detect_plugin_bundles

DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")


def _coerce_bool(value: Any, field: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    raise AppError(CODE_BAD_REQUEST, f"{field} 必须是布尔值", field=field)


def _coerce_port(value: Any, field: str) -> int:
    if isinstance(value, bool):
        raise AppError(CODE_BAD_REQUEST, f"{field} 必须是 0..65535 的端口号", field=field)
    try:
        port = int(value)
    except (TypeError, ValueError) as exc:
        raise AppError(CODE_BAD_REQUEST, f"{field} 必须是 0..65535 的端口号", field=field) from exc
    # 0 表示让系统分配随机端口（测试/临时监听用）
    if not (0 <= port <= 65535):
        raise AppError(CODE_BAD_REQUEST, f"{field} 越界：{port}（允许 0..65535）", field=field)
    return port


def _local_ip() -> str:
    """尽力取本机对外 IPv4（UDP connect 不发包）；取不到返回空串。"""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("10.255.255.255", 1))
            return str(sock.getsockname()[0])
        finally:
            sock.close()
    except OSError:
        return ""


def _safe_file_prefix(text: str) -> str:
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", str(text or "").strip()).strip(" ._")
    return value[:80]


class PublishingService:
    def __init__(
        self,
        store,
        paths,
        credentials,
        install_lookup: Callable[[str], dict[str, Any] | None] | None = None,
        source_lookup: Callable[[str], dict[str, Any] | None] | None = None,
        clock: Callable[[], float] = time.time,
        server_factory: Callable[[Any, str, int], Any] | None = None,
        max_upload_bytes: int = 512 * 1024 * 1024,
        http_timeout_s: float = 30.0,
        dingtalk=None,
    ) -> None:
        """构造发布用例。

        - store：`SqliteStore`（表结构由共享 schema 建好）；
        - paths：`AppPaths`（快照写 `paths.published`，推送临时包写 `paths.staging`）；
        - credentials：`Credentials`（推送写令牌从 `write_token_ref` 取）；
        - install_lookup / source_lookup：可选回调，缺省直接读共享库的 `installs` /
          `sources` 表（只读）；
        - server_factory(service, host, port)：可替换监听构造（测试用），缺省用
          `RepositoryHttpServer`。
        """
        self._store = store
        self._paths = paths
        self._credentials = credentials
        self._pstore = PublishingStore(store)
        self._install_lookup = install_lookup
        self._source_lookup = source_lookup
        self._clock = clock
        self._server_factory = server_factory
        self.max_upload_bytes = int(max_upload_bytes)
        self._http_timeout_s = float(http_timeout_s)
        self._dingtalk = dingtalk

        self._listener: Any | None = None
        self._bound_key: tuple[str, int] | None = None
        self._server_error = ""
        self._server_lock = threading.RLock()
        self._write_lock = threading.RLock()
        self._reader_lock = threading.Lock()
        # digest -> 正在下载的读者数；下架时读者归零后才清理快照文件
        self._readers: dict[str, int] = {}

    def _now(self) -> float:
        return float(self._clock())

    # ------------------------------------------------------------- 状态与视图

    def status(self) -> dict[str, Any]:
        settings = self._pstore.get_settings()
        return {
            "settings": settings.to_dict(),
            "server": self.server_state(),
            "items": [item.to_view() for item in self._pstore.list_published()],
            "shares": [share.to_view() for share in self._pstore.list_shares()],
        }

    def get_settings(self) -> ResourceServerSettings:
        return self._pstore.get_settings()

    def server_state(self) -> dict[str, Any]:
        with self._server_lock:
            settings = self._pstore.get_settings()
            listener = self._listener
            if listener is not None and getattr(listener, "running", True):
                return {
                    "running": True,
                    "host": str(getattr(listener, "host", settings.bind_host)),
                    "port": int(getattr(listener, "port", settings.bind_port)),
                    "error": self._server_error,
                }
            return {
                "running": False,
                "host": settings.bind_host,
                "port": int(settings.bind_port),
                "error": self._server_error,
            }

    # ------------------------------------------------------------- 资源服务生命周期

    def _make_server(self, host: str, port: int):
        if self._server_factory is not None:
            return self._server_factory(self, host, port)
        return RepositoryHttpServer(self, host=host, port=port)

    def _stop_listener(self) -> None:
        listener = self._listener
        self._listener = None
        self._bound_key = None
        if listener is not None:
            try:
                listener.stop()
            except Exception:  # noqa: BLE001 - 关停尽力而为
                pass

    def _reconcile(self, desired: ResourceServerSettings, *, raise_on_error: bool) -> bool:
        """把监听状态对齐到 desired；失败时尽量恢复原监听并记录错误。"""
        with self._server_lock:
            if not desired.enabled:
                self._stop_listener()
                self._server_error = ""
                return True

            current = self._listener
            desired_key = (desired.bind_host, int(desired.bind_port))
            if current is not None and getattr(current, "running", True) and self._bound_key == desired_key:
                self._server_error = ""
                return True

            old_listener = current
            old_key = self._bound_key
            old_host = str(getattr(old_listener, "host", "")) if old_listener is not None else ""
            old_port = int(getattr(old_listener, "port", 0)) if old_listener is not None else 0
            old_requested_port = old_key[1] if old_key is not None else old_port

            self._stop_listener()
            try:
                server = self._make_server(desired.bind_host, int(desired.bind_port))
                server.start()
            except OSError as exc:
                self._server_error = (
                    f"无法监听 {desired.bind_host}:{desired.bind_port}：{exc}"
                )
                # 回滚：原监听若还活着，按原地址重新拉起，保持「原状态」
                if old_listener is not None and old_host:
                    try:
                        restored = self._make_server(old_host, old_port)
                        restored.start()
                        self._listener = restored
                        self._bound_key = (old_key[0], old_requested_port) if old_key else None
                    except OSError:
                        self._listener = None
                        self._bound_key = None
                if raise_on_error:
                    raise
                return False

            self._listener = server
            self._bound_key = desired_key
            self._server_error = ""
            return True

    def start(self) -> dict[str, Any]:
        """按当前设置启动（或停止）监听；端口冲突抛 CODE_RESOURCE_OFF 并保持原状态。"""
        with self._server_lock:
            settings = self._pstore.get_settings()
            try:
                self._reconcile(settings, raise_on_error=True)
            except OSError as exc:
                raise AppError(
                    CODE_RESOURCE_OFF, self._server_error or f"资源服务启动失败：{exc}", field="bind_port"
                ) from exc
            return self.server_state()

    def stop(self) -> dict[str, Any]:
        with self._server_lock:
            self._stop_listener()
            self._server_error = ""
            return self.server_state()

    def reload(self) -> dict[str, Any]:
        """重新读取设置并同步监听；失败只记录在 server.error，不抛异常。"""
        with self._server_lock:
            settings = self._pstore.get_settings()
            self._reconcile(settings, raise_on_error=False)
            return self.server_state()

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        """更新资源服务设置；启用时立即尝试监听，失败回滚设置并抛错。"""
        with self._server_lock:
            old = self._pstore.get_settings()
            merged = old.to_dict()
            for key in ("enabled", "bind_host", "bind_port", "allow_upload", "public_url"):
                if key in patch and patch[key] is not None:
                    merged[key] = patch[key]
            enabled = _coerce_bool(merged["enabled"], "enabled")
            allow_upload = _coerce_bool(merged["allow_upload"], "allow_upload")
            bind_host = str(merged["bind_host"] or "").strip()
            if not bind_host:
                raise AppError(CODE_BAD_REQUEST, "bind_host 不能为空", field="bind_host")
            bind_port = _coerce_port(merged["bind_port"], "bind_port")
            public_url = str(merged.get("public_url") or "").strip().rstrip("/")
            if public_url:
                if not public_url.lower().startswith(("http://", "https://")):
                    raise AppError(
                        CODE_BAD_REQUEST,
                        "public_url 必须以 http:// 或 https:// 开头",
                        field="public_url",
                    )
                if len(public_url) > 512:
                    raise AppError(CODE_BAD_REQUEST, "public_url 过长（最多 512 字符）", field="public_url")
            candidate = ResourceServerSettings(
                enabled=enabled,
                bind_host=bind_host,
                bind_port=bind_port,
                allow_upload=allow_upload,
                public_url=public_url,
            )
            self._pstore.save_settings(
                enabled=candidate.enabled,
                bind_host=candidate.bind_host,
                bind_port=candidate.bind_port,
                allow_upload=candidate.allow_upload,
                public_url=candidate.public_url,
                updated_at=self._now(),
            )
            try:
                self._reconcile(candidate, raise_on_error=True)
            except OSError as exc:
                # 端口冲突：把设置恢复到原值，原监听已由 _reconcile 尝试恢复
                self._pstore.save_settings(
                    enabled=old.enabled,
                    bind_host=old.bind_host,
                    bind_port=old.bind_port,
                    allow_upload=old.allow_upload,
                    public_url=old.public_url,
                    updated_at=old.updated_at,
                )
                raise AppError(
                    CODE_RESOURCE_OFF,
                    self._server_error
                    or f"资源服务端口无法监听 {candidate.bind_host}:{candidate.bind_port}：{exc}",
                    field="bind_port",
                ) from exc
            return self.status()

    # ------------------------------------------------------------- 安装 / 资源源只读查询

    def _lookup_source(self, source_id: str) -> dict[str, Any] | None:
        if self._source_lookup is not None:
            return self._source_lookup(source_id)
        return self._pstore.find_source(source_id)

    def _require_install(self, install_id: str) -> dict[str, Any]:
        ident = str(install_id or "").strip()
        if not ident:
            raise AppError(CODE_BAD_REQUEST, "install_id 不能为空", field="install_id")
        if self._install_lookup is not None:
            install = self._install_lookup(ident)
        else:
            install = self._pstore.find_install(ident)
        if not install:
            raise AppError(CODE_APP_NOT_FOUND, f"安装不存在：{ident}", field="install_id")
        return install

    @staticmethod
    def _install_meta(install: dict[str, Any]) -> dict[str, str]:
        app_key = str(install.get("app_id") or install.get("id") or "").strip()
        name = str(install.get("name") or app_key).strip() or app_key
        version = str(install.get("version") or "").strip()
        return {
            "app_key": app_key,
            "name": name,
            "version": version,
            "category": str(install.get("category") or ""),
            "description": str(install.get("description") or ""),
            "entry": str(install.get("entry") or ""),
        }

    # ------------------------------------------------------------- 发布快照

    def create_snapshot(
        self,
        install_id: str,
        *,
        name: str | None = None,
        version: str | None = None,
        visible: bool = True,
    ) -> dict[str, Any]:
        """从安装目录生成不可变快照并写入 `published`。"""
        install = self._require_install(install_id)
        root = Path(str(install.get("install_path") or ""))
        if not root.is_dir():
            raise AppError(CODE_APP_INVALID, f"安装目录不存在：{root}", field="install_id")
        meta = self._install_meta(install)
        item_version = str(version if version is not None else meta["version"]).strip()
        if not item_version:
            raise AppError(CODE_BAD_REQUEST, "发布版本不能为空", field="version")
        item_name = str(name if name is not None else meta["name"]).strip() or meta["name"]
        app_key = meta["app_key"]
        if not app_key:
            raise AppError(CODE_APP_INVALID, "安装记录缺少 app_id，无法发布", field="install_id")

        manifest_map = package_io.parse_install_manifest(install.get("manifest_json"))
        included, excluded = package_io.plan_publish_files(root, manifest_map)
        if not included:
            raise AppError(
                CODE_PUBLISH_FAILED,
                "安装目录没有可发布的文件（可能全部被排除或目录为空）",
                field="install_id",
            )
        self._paths.ensure()
        archive = package_io.build_archive(root, included, self._paths.published)
        digest = archive["digest"]

        with self._write_lock:
            existing = self._pstore.find_active_by_app_version(app_key, item_version)
            same = [item for item in existing if item.digest == digest]
            if same:
                # 同版本同内容：幂等返回已有记录
                return same[0].to_view()
            if existing:
                raise AppError(
                    CODE_PUBLISH_FAILED,
                    f"同名同版本已发布不同内容（{app_key}@{item_version}），请更换版本号",
                    field="version",
                )
            now = self._now()
            item = PublishedItem(
                id=uuid.uuid4().hex,
                install_id=str(install.get("id") or install_id),
                name=item_name,
                version=item_version,
                category=meta["category"],
                description=meta["description"],
                entry=meta["entry"],
                digest=digest,
                size_bytes=int(archive["size_bytes"]),
                filename=Path(archive["path"]).name,
                manifest_json=json.dumps(
                    {
                        "app_key": app_key,
                        "source": "snapshot",
                        "files": archive["files"],
                        "excluded": excluded,
                    },
                    ensure_ascii=False,
                ),
                visible=bool(visible),
                created_at=now,
                deleted_at=None,
            )
            self._pstore.insert_published(item)
            return item.to_view()

    def delete_item(self, item_id: str) -> dict[str, Any]:
        """下架发布项（`visible=0, deleted_at`）；无读者且无其他引用时清理快照文件。"""
        with self._write_lock:
            item = self._pstore.get_published(item_id)
            if item is None or item.deleted_at is not None:
                raise AppError(CODE_NOT_FOUND, f"发布项不存在或已下架：{item_id}", field="item_id")
            self._pstore.mark_published_deleted(item_id, self._now())
            updated = self._pstore.get_published(item_id) or item
        self._maybe_cleanup_snapshot(item.digest)
        return updated.to_view()

    def list_items(self, *, include_deleted: bool = False) -> list[dict[str, Any]]:
        return [
            item.to_view()
            for item in self._pstore.list_published(include_deleted=include_deleted)
        ]

    # ------------------------------------------------------------- 下载读者引用计数

    def acquire_reader(self, digest: str) -> None:
        with self._reader_lock:
            self._readers[digest] = self._readers.get(digest, 0) + 1

    def release_reader(self, digest: str) -> None:
        with self._reader_lock:
            count = self._readers.get(digest, 0) - 1
            if count > 0:
                self._readers[digest] = count
                return
            self._readers.pop(digest, None)
        self._maybe_cleanup_snapshot(digest)

    def _maybe_cleanup_snapshot(self, digest: str) -> bool:
        """没有未删除的发布记录引用、也没有读者时，才删 `<digest>.zip`。"""
        if not DIGEST_RE.match(str(digest or "")):
            return False
        with self._reader_lock:
            if self._readers.get(digest, 0) > 0:
                return False
        with self._write_lock:
            if self._pstore.find_active_by_digest(digest):
                return False
            with self._reader_lock:
                if self._readers.get(digest, 0) > 0:
                    return False
                path = self._paths.published / f"{digest}.zip"
                try:
                    path.unlink(missing_ok=True)
                    return not path.exists()
                except OSError:
                    return False

    # ------------------------------------------------------------- 分享凭证

    def create_share(
        self,
        *,
        label: str = "",
        permission: str = "read",
        scopes: list[str] | tuple[str, ...] | None = None,
        expires_in_s: float | None = None,
        public_url: str | None = None,
    ) -> dict[str, Any]:
        perm = str(permission or "read").strip().lower()
        if perm not in ("read", "write"):
            raise AppError(CODE_BAD_REQUEST, "permission 只能是 read 或 write", field="permission")
        scope_list: list[str] = []
        if scopes is not None:
            if isinstance(scopes, str) or not isinstance(scopes, (list, tuple)):
                raise AppError(CODE_BAD_REQUEST, "scopes 必须是 app_key 列表", field="scopes")
            for raw in scopes:
                text = str(raw or "").strip()
                if text and text not in scope_list:
                    scope_list.append(text)
        expires_at: float | None = None
        if expires_in_s is not None:
            try:
                seconds = float(expires_in_s)
            except (TypeError, ValueError) as exc:
                raise AppError(
                    CODE_BAD_REQUEST, "expires_in_s 必须是数字", field="expires_in_s"
                ) from exc
            if seconds <= 0:
                raise AppError(
                    CODE_BAD_REQUEST, "expires_in_s 必须大于 0", field="expires_in_s"
                )
            expires_at = self._now() + seconds

        # 先校验并算出可达地址，再落库：public_url 非法时不能留下“令牌未知”的孤儿分享记录。
        state = self.server_state()
        settings = self._pstore.get_settings()
        host = state["host"] if state["running"] else settings.bind_host
        port = state["port"] if state["running"] else settings.bind_port
        explicit = str(
            public_url if public_url is not None else (settings.public_url or "")
        ).strip().rstrip("/")
        if explicit:
            if not explicit.lower().startswith(("http://", "https://")):
                raise AppError(
                    CODE_BAD_REQUEST,
                    "public_url 必须以 http:// 或 https:// 开头",
                    field="public_url",
                )
            base_url = explicit
        else:
            if host in ("", "0.0.0.0", "::"):
                # 对外分享不能用 127.0.0.1（对方机器上它指向自己）：尽量给出本机局域网地址。
                host = _local_ip() or "127.0.0.1"
            base_url = f"http://{host}:{int(port)}"

        token = secrets.token_urlsafe(32)
        now = self._now()
        share = Share(
            id=uuid.uuid4().hex,
            label=str(label or ""),
            token_hash=hashlib.sha256(token.encode("utf-8")).hexdigest(),
            token_prefix=token[:8],
            permission=perm,
            scopes=tuple(scope_list),
            expires_at=expires_at,
            revoked_at=None,
            created_at=now,
        )
        self._pstore.insert_share(share)
        # config_text 既能直接贴给对端（含 url/token/permission），也符合仓库配置文本
        # 的格式，方便对方一键导入为 native 源。
        config = {
            "format": "apphub-config-v1",
            "url": base_url,
            "token": token,
            "permission": perm,
            "scopes": scope_list,
            "sources": [
                {
                    "name": str(label or "AppHub 分享"),
                    "url": base_url,
                    "protocol": "native",
                }
            ],
            "default_token": token,
        }
        # 明文 token 只在本次返回（config_text 里已经包含一份，另外单独给一份便于调用方直接取）
        return {
            "share": share.to_view(),
            "token": token,
            "config_text": json.dumps(config, ensure_ascii=False),
        }

    def revoke_share(self, share_id: str) -> dict[str, Any]:
        share = self._pstore.get_share(share_id)
        if share is None:
            raise AppError(CODE_NOT_FOUND, f"分享凭证不存在：{share_id}", field="share_id")
        if share.revoked_at is None:
            self._pstore.revoke_share(share_id, self._now())
            share = self._pstore.get_share(share_id) or share
        return share.to_view()

    # ------------------------------------------------------------- 资源服务业务规则

    def resource_authorize(self, token: str) -> Share:
        text = str(token or "").strip()
        if not text:
            raise ResourceError(401, "unauthorized", "缺少 Authorization Bearer 令牌")
        token_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
        share = self._pstore.find_share_by_hash(token_hash)
        if share is None or not share.is_active(self._now()):
            raise ResourceError(401, "unauthorized", "令牌无效、已撤销或已过期")
        return share

    # 兼容别名：方便宿主/调试工具按动作命名调用
    get_status = status
    publish = create_snapshot

    @staticmethod
    def _catalog_item(item: PublishedItem) -> dict[str, Any]:
        return {
            "app_key": item.app_key,
            "name": item.name,
            "version": item.version,
            "category": item.category,
            "description": item.description,
            "entry": item.entry,
            "digest": item.digest,
            "size_bytes": int(item.size_bytes),
            "filename": item.filename,
            "published_at": item.created_at,
            "download_url": f"/v1/packages/{item.digest}",
        }

    def resource_catalog(self, share: Share, *, page: int = 1, page_size: int = 50) -> dict[str, Any]:
        page = max(1, int(page))
        page_size = min(max(1, int(page_size)), 1000)
        items = [
            item
            for item in self._pstore.list_published(visible_only=True)
            if share.allows_app(item.app_key)
        ]
        total = len(items)
        start = (page - 1) * page_size
        chunk = items[start : start + page_size]
        next_page = page + 1 if start + page_size < total else None
        return {
            "items": [self._catalog_item(item) for item in chunk],
            "total": total,
            "page": page,
            "page_size": page_size,
            "next_page": next_page,
        }

    def resource_package(self, share: Share, digest: str) -> tuple[PublishedItem, Path]:
        clean = str(digest or "").strip().lower()
        if not DIGEST_RE.match(clean):
            raise ResourceError(404, "not_found", "发布包不存在")
        candidates = [
            item
            for item in self._pstore.find_active_by_digest(clean)
            if item.visible
        ]
        if not candidates:
            raise ResourceError(404, "not_found", "发布包不存在或已下架")
        allowed = [item for item in candidates if share.allows_app(item.app_key)]
        if not allowed:
            raise ResourceError(403, "forbidden", "该凭证无权访问此应用")
        item = allowed[0]
        path = self._paths.published / f"{clean}.zip"
        if not path.is_file():
            raise ResourceError(404, "not_found", "发布快照文件不存在")
        return item, path

    def _store_snapshot_bytes(self, digest: str, data: bytes) -> Path:
        self._paths.ensure()
        target = self._paths.published / f"{digest}.zip"
        if target.is_file():
            return target
        tmp = self._paths.published / f".tmp-{uuid.uuid4().hex}.zip"
        try:
            tmp.write_bytes(data)
            if target.exists():
                tmp.unlink(missing_ok=True)
            else:
                os.replace(tmp, target)
        except BaseException:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return target

    def resource_upload(self, share: Share, meta: dict[str, Any], body: bytes) -> dict[str, Any]:
        if share.permission != "write":
            raise ResourceError(403, "forbidden", "该凭证只有读取权限，不能上传")
        settings = self._pstore.get_settings()
        if not settings.allow_upload:
            raise ResourceError(403, "upload_disabled", "资源服务未开启接收上传")
        if not isinstance(meta, dict):
            raise ResourceError(400, "bad_request", "X-App-Meta 必须是 JSON 对象")
        app_key = str(meta.get("app_key") or "").strip()
        version = str(meta.get("version") or "").strip()
        if not app_key:
            raise ResourceError(400, "bad_request", "X-App-Meta 缺少 app_key")
        if not version:
            raise ResourceError(400, "bad_request", "X-App-Meta 缺少 version")
        if not share.allows_app(app_key):
            raise ResourceError(403, "forbidden", "该凭证的 scopes 不允许上传此应用")
        if not body:
            raise ResourceError(400, "bad_request", "上传内容为空")
        if len(body) > self.max_upload_bytes:
            raise ResourceError(413, "too_large", "上传包超过大小上限")
        try:
            info = package_io.inspect_zip_bytes(bytes(body))
        except ValueError as exc:
            raise ResourceError(400, "bad_request", str(exc)) from exc
        digest = package_io.sha256_bytes(bytes(body))
        name = str(meta.get("name") or app_key).strip() or app_key
        category = str(meta.get("category") or "").strip()
        description = str(meta.get("description") or "").strip()
        entry = str(meta.get("entry") or "").strip()

        with self._write_lock:
            existing = self._pstore.find_active_by_app_version(app_key, version)
            same = [item for item in existing if item.digest == digest]
            if same:
                self._store_snapshot_bytes(digest, bytes(body))
                return {"digest": digest, "app_key": app_key, "version": version}
            if existing:
                raise ResourceError(
                    409,
                    "conflict",
                    f"同名同版本已发布不同内容：{app_key}@{version}，请更换版本号",
                )
            self._store_snapshot_bytes(digest, bytes(body))
            item = PublishedItem(
                id=uuid.uuid4().hex,
                install_id="",
                name=name,
                version=version,
                category=category,
                description=description,
                entry=entry,
                digest=digest,
                size_bytes=len(body),
                filename=f"{digest}.zip",
                manifest_json=json.dumps(
                    {"app_key": app_key, "source": "upload", "files": info["files"]},
                    ensure_ascii=False,
                ),
                visible=True,
                created_at=self._now(),
                deleted_at=None,
            )
            self._pstore.insert_published(item)
        return {"digest": digest, "app_key": app_key, "version": version}

    # ------------------------------------------------------------- 推送

    def _write_token(self, source: dict[str, Any]) -> str:
        ref = str(source.get("write_token_ref") or "").strip()
        if not ref:
            return ""
        return str(self._credentials.get(ref) or "")

    def push(self, install_id: str, source_id: str) -> dict[str, Any]:
        """打包安装并推送到目标资源源。"""
        install = self._require_install(install_id)
        source_key = str(source_id or "").strip()
        if not source_key:
            raise AppError(CODE_BAD_REQUEST, "source_id 不能为空", field="source_id")
        source = self._lookup_source(source_key)
        if source is None:
            raise AppError(CODE_NOT_FOUND, f"资源源不存在：{source_key}", field="source_id")
        if not bool(source.get("enabled", 1)):
            raise AppError(CODE_REPO_LOCKED, f"资源源已禁用：{source_key}", field="source_id")
        if source.get("is_public"):
            raise AppError(CODE_PUBLISH_FAILED, "公开源只读，不支持推送", field="source_id")
        protocol = str(source.get("protocol") or "appbox").strip().lower()
        if protocol not in ("native", "appbox", "dingtalk"):
            raise AppError(CODE_PUBLISH_FAILED, f"不支持的资源源协议：{protocol}", field="protocol")
        if protocol == "dingtalk" and self._dingtalk is None:
            raise AppError(CODE_PUBLISH_FAILED, "钉钉集成未启用，无法推送到钉盘源", field="source_id")

        root = Path(str(install.get("install_path") or ""))
        if not root.is_dir():
            raise AppError(CODE_APP_INVALID, f"安装目录不存在：{root}", field="install_id")
        meta = self._install_meta(install)
        if not meta["app_key"] or not meta["version"]:
            raise AppError(CODE_APP_INVALID, "安装记录缺少 app_id 或 version，无法推送", field="install_id")
        manifest_map = package_io.parse_install_manifest(install.get("manifest_json"))
        included, _excluded = package_io.plan_publish_files(root, manifest_map)
        if not included:
            raise AppError(CODE_PUBLISH_FAILED, "安装目录没有可推送的文件", field="install_id")

        self._paths.ensure()
        tmp_dir = Path(tempfile.mkdtemp(prefix="push-", dir=str(self._paths.staging)))
        try:
            archive = package_io.build_archive(root, included, tmp_dir)
            zip_path = Path(archive["path"])
            if protocol == "native":
                remote = self._push_native(source, meta, zip_path)
            elif protocol == "dingtalk":
                remote = self._push_dingtalk(
                    source, install, meta, zip_path, tmp_dir, root
                )
            else:
                remote = self._push_appbox(source, meta, zip_path, archive["digest"])
            return {
                "digest": archive["digest"],
                "source_id": source_key,
                "app_key": meta["app_key"],
                "version": meta["version"],
                "protocol": protocol,
                "remote": remote,
            }
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def _push_native(
        self, source: dict[str, Any], meta: dict[str, str], zip_path: Path
    ) -> dict[str, Any]:
        base_url = str(source.get("url") or "").strip().rstrip("/")
        if not base_url:
            raise AppError(CODE_PUBLISH_FAILED, "目标资源源缺少地址", field="source_id")
        token = self._write_token(source)
        if not token:
            raise AppError(
                CODE_REPO_AUTH, "目标资源源未配置写令牌，无法推送", field="write_token"
            )
        data = zip_path.read_bytes()
        meta_header = base64.b64encode(
            json.dumps(meta, ensure_ascii=False).encode("utf-8")
        ).decode("ascii")
        endpoint = ascii_http_url(f"{base_url}/v1/uploads")
        if not endpoint.lower().startswith(("http://", "https://")):
            raise AppError(
                CODE_PUBLISH_FAILED, "目标资源源地址必须是 HTTP(S)", field="source_id"
            )
        request = urllib.request.Request(
            endpoint,
            data=data,
            method="POST",
            headers={
                "Authorization": f"Bearer {token}",
                "X-App-Meta": meta_header,
                "Content-Type": "application/zip",
                "Content-Length": str(len(data)),
                "User-Agent": "apphub/0.1.0",
            },
        )
        try:
            with open_safe_url(request, timeout=self._http_timeout_s) as response:
                text = response.read().decode("utf-8", "replace")
                try:
                    parsed: Any = json.loads(text) if text.strip() else {}
                except ValueError:
                    parsed = {"text": text[:1000]}
                return {"status": int(getattr(response, "status", 200)), "body": parsed}
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:500]
            except Exception:  # noqa: BLE001
                detail = ""
            hint = "；目标仓库已存在同名同版本的不同内容" if exc.code == 409 else ""
            raise AppError(
                CODE_PUBLISH_FAILED,
                f"推送失败（HTTP {exc.code}）{hint}：{detail}".strip(),
                field="source_id",
            ) from exc
        except (urllib.error.URLError, OSError, TimeoutError, UnicodeError) as exc:
            raise AppError(
                CODE_PUBLISH_FAILED, f"推送失败：联系不上目标资源源（{exc}）", field="source_id"
            ) from exc

    def _push_appbox(
        self,
        source: dict[str, Any],
        meta: dict[str, str],
        zip_path: Path,
        digest: str,
    ) -> dict[str, Any]:
        base_url = str(source.get("url") or "").strip().rstrip("/")
        if not base_url:
            raise AppError(CODE_PUBLISH_FAILED, "目标资源源缺少地址", field="source_id")
        token = self._write_token(source)
        if not token:
            raise AppError(
                CODE_PUBLISH_FAILED,
                "该旧源未配置写令牌，无法调用 /uploadfile",
                field="write_token",
            )
        # 旧协议端点：token 只放请求头与表单字段，绝不拼进 URL 查询串
        endpoint = ascii_http_url(f"{base_url}/uploadfile")
        if not endpoint.lower().startswith(("http://", "https://")):
            raise AppError(
                CODE_PUBLISH_FAILED, "目标资源源地址必须是 HTTP(S)", field="source_id"
            )
        boundary = f"----apphub{uuid.uuid4().hex}"
        filename = (
            f"{meta.get('app_key', 'app')}_{meta.get('version', '0')}.zip".replace('"', "")
        )
        parts: list[bytes] = []

        def add_field(field: str, value: str) -> None:
            parts.append(
                (
                    f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="{field}"\r\n\r\n'
                    f"{value}\r\n"
                ).encode("utf-8")
            )

        add_field("token", token)
        for key in ("app_key", "name", "version", "category", "description", "entry"):
            add_field(key, str(meta.get(key) or ""))
        add_field("digest", digest)
        parts.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
                "Content-Type: application/zip\r\n\r\n"
            ).encode("utf-8")
        )
        parts.append(zip_path.read_bytes())
        parts.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
        body = b"".join(parts)
        request = urllib.request.Request(
            endpoint,
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Content-Length": str(len(body)),
                "User-Agent": "apphub/0.1.0",
            },
        )
        try:
            with open_safe_url(request, timeout=self._http_timeout_s) as response:
                text = response.read().decode("utf-8", "replace")
                return {"status": int(getattr(response, "status", 200)), "body": text[:1000]}
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:500]
            except Exception:  # noqa: BLE001
                detail = ""
            if exc.code in (404, 405, 501):
                raise AppError(
                    CODE_PUBLISH_FAILED,
                    f"目标旧服务不支持 /uploadfile（HTTP {exc.code}），无法完成推送；"
                    "请改用原生协议资源源",
                    field="source_id",
                ) from exc
            raise AppError(
                CODE_PUBLISH_FAILED,
                f"旧协议推送失败（HTTP {exc.code}）：{detail}".strip(),
                field="source_id",
            ) from exc
        except (urllib.error.URLError, OSError, TimeoutError, UnicodeError) as exc:
            raise AppError(
                CODE_PUBLISH_FAILED, f"推送失败：联系不上目标旧源（{exc}）", field="source_id"
            ) from exc

    def _push_dingtalk(
        self,
        source: dict[str, Any],
        install: dict[str, Any],
        meta: dict[str, str],
        zip_path: Path,
        tmp_dir: Path,
        install_root: Path,
    ) -> dict[str, Any]:
        """推送安装包到钉盘文件夹，并同步生成/更新同名 AppItem yml。"""
        if self._dingtalk is None:
            raise AppError(CODE_PUBLISH_FAILED, "钉钉集成未启用", field="source_id")
        auth_id = str(source.get("auth_id") or "").strip()
        space_id = str(source.get("space_id") or "").strip()
        space_type = normalize_space_type(source.get("space_type"))
        is_wiki = is_wiki_space_type(space_type)
        folder_id = str(
            source.get("folder_id") or source.get("root_folder_id") or ""
        ).strip()
        # 知识库根目录没有 rootFolderId：workspaceId + 空 folder_id 是合法目标；
        # 钉盘仍然必须有明确的目标文件夹。
        if not auth_id or (is_wiki and not space_id) or (not is_wiki and not folder_id):
            raise AppError(
                CODE_PUBLISH_FAILED,
                "钉盘仓库源缺少钉钉授权或目标文件夹/知识库空间",
                field="source_id",
            )
        app_row = self._pstore.find_app(str(install.get("app_id") or "")) or {}
        raw_prefix = (
            str(app_row.get("external_id") or "").strip()
            or str(app_row.get("name") or "").strip()
            or str(install.get("name") or "").strip()
            or str(meta.get("name") or "").strip()
            or "app"
        )
        prefix = _safe_file_prefix(raw_prefix) or "app"
        version = _safe_file_prefix(str(meta.get("version") or "0.1")) or "0.1"
        zip_name = f"{prefix}_{version}.zip"
        yml_name = f"{prefix}_{version}.yml"

        # 先列目标文件夹：同名 zip 一律拒绝覆盖；同名 yml 已存在则读取并合并更新。
        listing = self._dingtalk.list_folder(
            auth_id,
            folder_id,
            space_id=space_id,
            space_type=space_type,
        )
        if listing.get("truncated"):
            raise AppError(
                CODE_PUBLISH_FAILED,
                "目标钉盘文件夹数量较多或分页不完整，无法可靠检查同名文件，已停止上传",
                field="source_id",
            )
        entries = listing.get("files") or []
        def _is_file_entry(item: dict[str, Any]) -> bool:
            # 目录里可能有与包同名、以 .zip/.yml 结尾的文件夹；同名冲突检查
            # 只能针对文件，不能把文件夹当成已有包或 AppItem 描述。
            return str(item.get("type") or "FILE").upper() != "FOLDER"

        existing_zip = next(
            (
                item
                for item in entries
                if _is_file_entry(item)
                and str(item.get("name") or "").lower() == zip_name.lower()
            ),
            None,
        )
        if existing_zip is not None:
            raise AppError(
                CODE_PUBLISH_FAILED,
                f"目标钉盘文件夹已存在同名应用包：{zip_name}，已拒绝覆盖；请先调整版本号或手动处理远端文件",
                field="source_id",
            )
        yml_candidates = {yml_name.lower(), f"{prefix}_{version}.yaml".lower()}
        existing_yml = next(
            (
                item
                for item in entries
                if _is_file_entry(item)
                and str(item.get("name") or "").lower() in yml_candidates
            ),
            None,
        )
        if existing_yml is not None:
            # 已有 .yaml 时沿用原文件名更新，避免再生成一份同名 .yml。
            yml_name = str(existing_yml.get("name") or yml_name)
        existing_raw: dict[str, Any] = {}
        existing_yml_node_id = ""
        if existing_yml is not None:
            existing_yml_node_id = str(existing_yml.get("node_id") or "")
            if not existing_yml_node_id:
                raise AppError(
                    CODE_PUBLISH_FAILED,
                    f"目标钉盘里已有 {yml_name} 但缺少节点 ID，无法安全更新",
                    field="source_id",
                )
            try:
                existing_text = self._dingtalk.download_text(auth_id, existing_yml_node_id)
                ensure_single_appitem_document(existing_text)
                existing_raw = parse_appitem_raw(existing_text)
            except Exception as exc:  # noqa: BLE001
                raise AppError(
                    CODE_PUBLISH_FAILED,
                    f"读取或校验已有的 {yml_name} 失败，已停止以免破坏原描述：{exc}",
                    field="source_id",
                ) from exc

        app_hub_plugin = False
        try:
            detected = detect_plugin_bundles(install_root)
            app_hub_plugin = bool(detected.get("plugins"))
        except Exception:  # noqa: BLE001 - 插件识别失败不影响普通应用推送
            app_hub_plugin = False

        yml_text = build_appitem_yaml(
            name=str(app_row.get("name") or install.get("name") or prefix),
            uri=prefix,
            version=version,
            init_file=str(install.get("entry") or ""),
            description=str(
                install.get("description") or app_row.get("description") or ""
            ),
            category=str(install.get("category") or app_row.get("category") or ""),
            size_text=human_size(zip_path.stat().st_size),
            app_hub_plugin=app_hub_plugin,
            existing=existing_raw,
        )
        yml_path = tmp_dir / "appitem.yml"
        yml_path.write_text(yml_text, encoding="utf-8")

        zip_result = self._dingtalk.upload_file(
            auth_id,
            zip_path,
            folder_id=folder_id,
            space_id=space_id,
            remote_name=zip_name,
            space_type=space_type,
        )
        zip_node_id = str(zip_result.get("node_id") or "")
        if not zip_node_id:
            # 上传回执没带 ID 时再列一次目录核对，绝不假设上传失败或成功。
            for _ in range(3):
                time.sleep(0.5)
                refreshed = self._dingtalk.list_folder(
                    auth_id,
                    folder_id,
                    space_id=space_id,
                    space_type=space_type,
                )
                if refreshed.get("truncated"):
                    break
                found = next(
                    (
                        item
                        for item in refreshed.get("files") or []
                        if str(item.get("type") or "FILE").upper() != "FOLDER"
                        and str(item.get("name") or "").lower() == zip_name.lower()
                    ),
                    None,
                )
                if found is not None:
                    zip_node_id = str(found.get("node_id") or "")
                    break
        if not zip_node_id:
            raise AppError(
                CODE_PUBLISH_FAILED,
                f"应用包 {zip_name} 上传回执未包含节点 ID，且补查目录未确认是否已写入（可能已上传）；"
                "请先到钉盘目标目录确认后再重试，已停止写入 AppItem yml",
                field="source_id",
            )

        try:
            yml_result = self._dingtalk.upload_file(
                auth_id,
                yml_path,
                folder_id=folder_id,
                space_id=space_id,
                remote_name=yml_name,
                overwrite_node_id=existing_yml_node_id,
                space_type=space_type,
            )
        except Exception as exc:  # noqa: BLE001 - yml 失败要尽力回滚刚上传的 zip
            rollback_note = "已回滚应用包"
            try:
                self._dingtalk.delete_node(
                    auth_id,
                    zip_node_id,
                    space_id=space_id,
                    space_type=space_type,
                )
            except Exception as rollback_exc:  # noqa: BLE001
                rollback_note = f"回滚应用包失败：{rollback_exc}"
            # 知识库覆盖同名节点依赖 dws drive +upload --node --workspace；
            # 若该版本 dws 不支持，会在这里明确报错并回滚刚上传的 zip。
            overwrite_hint = (
                "（知识库同名 yml 覆盖使用 dws drive +upload --node --workspace）"
                if is_wiki and existing_yml_node_id
                else ""
            )
            raise AppError(
                CODE_PUBLISH_FAILED,
                f"同名 AppItem yml 上传失败{overwrite_hint}：{exc}；{rollback_note}",
                field="source_id",
            ) from exc

        return {
            "zip": {
                "node_id": zip_node_id,
                "name": zip_name,
                "size": zip_path.stat().st_size,
            },
            "yml": {
                "node_id": str(yml_result.get("node_id") or existing_yml_node_id),
                "name": yml_name,
                "updated": bool(existing_yml_node_id),
            },
        }
