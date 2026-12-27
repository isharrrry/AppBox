"""仓库（P4）：源设置、解锁规则、目录缓存刷新、配置导入导出与恢复。

构造约定：`RepositoryService(store, credentials, paths)`。
所有会发起外网请求的端点先过 `require_unlocked()`；配置/设置/预览不受锁限制。
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from typing import Any
from urllib.parse import urlsplit

from apphub.application.shared.urls import http_origin

from apphub_apps_lib.apps.usecase import AppService
from apphub_apps_lib.dingtalk.space import (
    is_known_space_type,
    is_wiki_space_type,
    normalize_space_type,
)
from apphub_apps_lib.repositories import client as repository_client
from apphub_apps_lib.repositories.model import (
    catalog_icon,
    catalog_item_view,
    mask_token,
    source_public_view,
    source_summary_view,
)
from apphub_apps_lib.repositories.storage import RepositoryStore
from apphub.application.shared.errors import (
    CODE_BAD_REQUEST,
    CODE_CONFIG_INVALID,
    CODE_NOT_FOUND,
    CODE_REPO_AUTH,
    CODE_REPO_LOCKED,
    AppError,
)

CONFIG_FORMAT = "apphub-config-v1"
CONFIG_BACKUP_REF = "config-backup"
DEFAULT_TOKEN_REF = "repo-default"


class RepositoryService:
    def __init__(self, store, credentials, paths, *, dingtalk=None) -> None:
        self._store = store
        self._credentials = credentials
        self._paths = paths
        self._dingtalk = dingtalk
        self._paths.ensure()
        self._repo = RepositoryStore(store)
        # 同一源并发刷新合并成一次在途请求：第一个线程真正发请求，
        # 其余线程等待它的结果（不是各自再打一遍远端）。
        self._refresh_guard = threading.Lock()
        self._inflight: dict[str, dict] = {}

    # ------------------------------------------------------------- 令牌/解锁

    def _default_token(self) -> str:
        return self._credentials.get(DEFAULT_TOKEN_REF) or ""

    def _source_token(self, source_row: dict) -> str:
        source_id = str(source_row.get("id") or "")
        ref = str(source_row.get("read_token_ref") or "") or (
            f"source-{source_id}" if source_id else ""
        )
        return self._credentials.get(ref) if ref else ""

    def _source_write_token(self, source_row: dict) -> str:
        source_id = str(source_row.get("id") or "")
        ref = str(source_row.get("write_token_ref") or "") or (
            f"source-{source_id}-write" if source_id else ""
        )
        return self._credentials.get(ref) if ref else ""

    def is_unlocked(self) -> bool:
        sources = self._repo.list_sources()
        enabled = [row for row in sources if row.get("enabled")]
        return any(self._readable(row) for row in enabled)

    def _readable(self, source: dict) -> bool:
        protocol = str(source.get("protocol") or "appbox").strip().lower()
        if protocol == "dingtalk":
            if not source.get("enabled"):
                return False
            auth_id = str(source.get("auth_id") or "").strip()
            if not auth_id:
                return False
            space_id = str(source.get("space_id") or "").strip()
            space_type = normalize_space_type(source.get("space_type"))
            if is_wiki_space_type(space_type):
                # 知识库根目录可能没有 rootFolderId：只要绑定了 workspaceId 就可读，
                # 空 folder_id 表示从知识库根目录开始扫描。
                return bool(space_id)
            root_folder = str(source.get("root_folder_id") or "").strip()
            folder_id = str(source.get("folder_id") or "").strip()
            return bool((space_id or root_folder) and (folder_id or root_folder))
        return bool(source.get("enabled") and (
            source.get("is_public") or self._source_token(source).strip() or self._default_token().strip()
        ))

    def require_readable(self, source_id: str) -> dict:
        source = self._repo.get_source(source_id)
        if source is None:
            raise AppError(CODE_NOT_FOUND, f"仓库不存在：{source_id}", field="source_id")
        if not self._readable(source):
            raise AppError(CODE_REPO_LOCKED, f"仓库已禁用或缺少读令牌：{source_id}", field="source_id")
        return source

    def require_unlocked(self) -> None:
        if not self.is_unlocked():
            raise AppError(
                CODE_REPO_LOCKED,
                "请先启用仓库：私有源需设置读令牌，公开源请明确勾选匿名访问，钉盘源需先添加授权",
                field="repositories",
            )

    # ------------------------------------------------------------- 设置

    def settings(self) -> dict:
        sources_out = []
        for row in self._repo.list_sources():
            meta = self._repo.get_meta(str(row["id"])) or {}
            sources_out.append(
                source_public_view(
                    row,
                    token=self._source_token(row),
                    write_token=self._source_write_token(row),
                    stale=bool(meta.get("error")),
                    entry_count=int(meta.get("entry_count") or 0),
                )
            )
        return {
            "unlocked": self.is_unlocked(),
            "sources": sources_out,
            "resource_server": self._repo.get_resource_server_settings(),
            "has_token": bool(self._default_token()),
            "token_mask": mask_token(self._default_token()),
        }

    def update_settings(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise AppError(CODE_BAD_REQUEST, "设置必须是对象", field="settings")
        existing_rows = {str(row["id"]): row for row in self._repo.list_sources()}
        # 凭据变更先暂存，等所有源校验通过且数据库替换成功后再落盘；
        # 避免后续行校验失败时把仍然有效的旧源令牌提前删掉。
        cred_sets: dict[str, str] = {}
        cred_deletes: set[str] = set()
        default_token_update: str | None = None

        if "token" in payload and payload.get("token") is not None:
            default_token_update = str(payload.get("token") or "")

        if "sources" not in payload or payload.get("sources") is None:
            rows = [dict(row) for row in existing_rows.values()]
            removed_ids: list[str] = []
        else:
            raw_sources = payload.get("sources")
            if not isinstance(raw_sources, list):
                raise AppError(CODE_BAD_REQUEST, "sources 必须是列表", field="sources")
            rows = []
            used_ids: set[str] = set()
            for index, raw in enumerate(raw_sources, start=1):
                if not isinstance(raw, dict):
                    raise AppError(CODE_BAD_REQUEST, f"第 {index} 个源必须是对象", field="sources")
                raw_id = str(raw.get("id") or "").strip()
                existing_for_protocol = existing_rows.get(raw_id) if raw_id else None
                protocol = str(
                    raw.get("protocol")
                    or (existing_for_protocol.get("protocol") if existing_for_protocol else "appbox")
                    or "appbox"
                ).strip().lower()
                if protocol not in ("appbox", "native", "dingtalk"):
                    raise AppError(
                        CODE_BAD_REQUEST,
                        f"源 {raw_id or index} 的协议不支持：{protocol}",
                        field="protocol",
                    )
                url = str(raw.get("url") or "").strip()
                if protocol != "dingtalk" and not url:
                    raise AppError(CODE_BAD_REQUEST, f"第 {index} 个源缺少 url", field="url")
                source_id = raw_id
                if not source_id:
                    seed = str(
                        raw.get("name")
                        or raw.get("space_name")
                        or url
                        or raw.get("space_id")
                        or ""
                    ).strip()
                    source_id = self._generate_source_id(
                        seed,
                        url or (f"dingtalk-{raw.get('space_id') or 'space'}" if protocol == "dingtalk" else ""),
                        used_ids,
                    )
                base_id = source_id
                suffix = 2
                while source_id in used_ids:
                    source_id = f"{base_id}-{suffix}"
                    suffix += 1
                used_ids.add(source_id)
                existing = existing_rows.get(source_id)
                name = str(
                    raw.get("name")
                    or raw.get("space_name")
                    or (existing.get("name") if existing else "")
                    or source_id
                ).strip()
                enabled = bool(
                    raw.get("enabled", existing.get("enabled") if existing else True)
                )
                auth_id = space_id = space_name = ""
                space_type = ""
                root_folder_id = folder_id = folder_path = ""
                scan_depth = 3
                if protocol == "dingtalk":
                    def pick(key: str) -> str:
                        """显式给键就按给定值（允许清空），没给键才沿用旧值。"""

                        if key in raw and raw.get(key) is not None:
                            return str(raw.get(key) or "").strip()
                        return str(existing.get(key) or "").strip() if existing else ""

                    auth_id = pick("auth_id")
                    space_type = normalize_space_type(pick("space_type"))
                    if not is_known_space_type(space_type):
                        raise AppError(
                            CODE_BAD_REQUEST,
                            f"源 {source_id} 的空间类型不支持：{space_type}",
                            field="space_type",
                        )
                    is_wiki = is_wiki_space_type(space_type)
                    space_id = pick("space_id")
                    space_name = pick("space_name")
                    root_folder_id = pick("root_folder_id")
                    folder_id = pick("folder_id")
                    folder_path = pick("folder_path")
                    if not auth_id:
                        raise AppError(
                            CODE_BAD_REQUEST,
                            f"源 {source_id} 缺少钉钉授权 auth_id",
                            field="auth_id",
                        )
                    if is_wiki:
                        # 知识库没有稳定的空间根节点 ID：workspaceId 即唯一必需定位，
                        # root_folder_id / folder_id 都允许为空（空=从库根扫描）。
                        if not space_id:
                            raise AppError(
                                CODE_BAD_REQUEST,
                                f"源 {source_id} 的知识库源缺少 space_id（workspaceId）",
                                field="space_id",
                            )
                        # 注意：即使接口将来返回 rootNodeId/rootFolderId，也不能用
                        # root_folder_id 回填空 folder_id——知识库根必须通过
                        # “不传 --folder”表达，回填后会被当成根节点文件夹。
                    else:
                        if not (space_id or root_folder_id):
                            raise AppError(
                                CODE_BAD_REQUEST,
                                f"源 {source_id} 缺少钉盘空间 space_id / root_folder_id",
                                field="space_id",
                            )
                        if not root_folder_id:
                            root_folder_id = folder_id
                        if not folder_id:
                            folder_id = root_folder_id
                        if not folder_id:
                            raise AppError(
                                CODE_BAD_REQUEST,
                                f"源 {source_id} 缺少钉盘文件夹 folder_id",
                                field="folder_id",
                            )
                        if (
                            folder_id != root_folder_id
                            and not folder_path
                            and (existing is None or str(existing.get("folder_id") or "") != folder_id)
                        ):
                            raise AppError(
                                CODE_BAD_REQUEST,
                                f"源 {source_id} 选择了子目录但缺少从空间根开始的 folder_path",
                                field="folder_path",
                            )
                    if self._dingtalk is not None:
                        self._dingtalk.get_account_meta(auth_id)
                    scan_depth = self._parse_scan_depth(
                        raw.get("scan_depth"),
                        existing.get("scan_depth") if existing else 3,
                    )
                    url = url or f"dingtalk://{space_id or root_folder_id}/{folder_id}"
                    is_public = False
                    # 钉盘源不使用仓库令牌；清掉可能残留的旧引用。
                    old_refs = {
                        str(existing.get("read_token_ref") or "") if existing else "",
                        str(existing.get("write_token_ref") or "") if existing else "",
                        f"source-{source_id}",
                        f"source-{source_id}-write",
                    }
                    for ref in old_refs:
                        if ref:
                            cred_sets.pop(ref, None)
                            cred_deletes.add(ref)
                    read_ref = ""
                    write_ref = ""
                    has_write = 0
                else:
                    is_public = bool(
                        raw.get("is_public", existing.get("is_public") if existing else False)
                    )
                    if is_public:
                        raw = {**raw, "token": "", "write_token": ""}
                    # 令牌三态：未给键 = 保留；给了空串 = 清除；非空 = 覆盖。
                    if "token" in raw and raw.get("token") is not None:
                        token_value = str(raw.get("token") or "")
                        if token_value:
                            cred_deletes.discard(f"source-{source_id}")
                            cred_sets[f"source-{source_id}"] = token_value
                            read_ref = f"source-{source_id}"
                        else:
                            cred_sets.pop(f"source-{source_id}", None)
                            cred_deletes.add(f"source-{source_id}")
                            read_ref = ""
                    elif existing:
                        read_ref = str(existing.get("read_token_ref") or "")
                        if not read_ref and self._credentials.get(f"source-{source_id}"):
                            read_ref = f"source-{source_id}"
                    else:
                        read_ref = ""

                    if "write_token" in raw and raw.get("write_token") is not None:
                        write_value = str(raw.get("write_token") or "")
                        if write_value:
                            cred_deletes.discard(f"source-{source_id}-write")
                            cred_sets[f"source-{source_id}-write"] = write_value
                            write_ref = f"source-{source_id}-write"
                            has_write = 1
                        else:
                            cred_sets.pop(f"source-{source_id}-write", None)
                            cred_deletes.add(f"source-{source_id}-write")
                            write_ref = ""
                            has_write = 0
                    elif existing:
                        write_ref = str(existing.get("write_token_ref") or "")
                        has_write = int(existing.get("has_write") or 0)
                    else:
                        write_ref = ""
                        has_write = 0

                rows.append(
                    {
                        "id": source_id,
                        "name": name,
                        "url": url.rstrip("/") if url.lower().startswith(("http://", "https://")) else url,
                        "protocol": protocol,
                        "is_public": is_public,
                        "read_token_ref": read_ref,
                        "write_token_ref": write_ref,
                        "has_write": has_write,
                        "auth_id": auth_id,
                        "space_id": space_id,
                        "space_type": space_type,
                        "space_name": space_name,
                        "root_folder_id": root_folder_id,
                        "folder_id": folder_id,
                        "folder_path": folder_path,
                        "scan_depth": scan_depth,
                        "enabled": enabled,
                    }
                )
            incoming_ids = {row["id"] for row in rows}
            removed_ids = [sid for sid in existing_rows if sid not in incoming_ids]

        replaced_removed = self._repo.replace_sources(rows)
        for source_id in sorted(set(removed_ids) | set(replaced_removed)):
            old = existing_rows.get(source_id) or {}
            old_ref = str(old.get("read_token_ref") or "")
            old_write_ref = str(old.get("write_token_ref") or "")
            for ref in {old_ref, old_write_ref, f"source-{source_id}", f"source-{source_id}-write"}:
                if ref:
                    cred_sets.pop(ref, None)
                    cred_deletes.add(ref)

        for ref in sorted(cred_deletes):
            self._credentials.delete(ref)
        for ref, value in cred_sets.items():
            self._credentials.set(ref, value)
        if default_token_update is not None:
            self._credentials.set(DEFAULT_TOKEN_REF, default_token_update)

        active_ids = [row["id"] for row in rows if row.get("enabled")]
        self._repo.pause_transfers_for_invalid_sources(active_ids)
        return self.settings()

    @staticmethod
    def _parse_scan_depth(value: Any, default: Any = 3) -> int:
        raw = value if value not in (None, "") else default
        try:
            depth = int(raw)
        except (TypeError, ValueError) as exc:
            raise AppError(
                CODE_BAD_REQUEST,
                "钉盘扫描深度必须是 1..5 的整数",
                field="scan_depth",
            ) from exc
        if not (1 <= depth <= 5):
            raise AppError(
                CODE_BAD_REQUEST,
                "钉盘扫描深度必须在 1..5 之间",
                field="scan_depth",
            )
        return depth

    @staticmethod
    def _generate_source_id(name: str, url: str, taken: set[str]) -> str:
        base = re.sub(r"[^A-Za-z0-9._-]+", "-", name or "").strip("-._").lower()
        if not base:
            base = re.sub(r"[^A-Za-z0-9._-]+", "-", url or "").strip("-._").lower()
        if not base:
            base = "source"
        base = base[:40]
        candidate = base
        suffix = 2
        while candidate in taken:
            candidate = f"{base}-{suffix}"
            suffix += 1
        return candidate

    # ------------------------------------------------------------- 刷新/目录

    def refresh(self, source_id: str = "") -> dict:
        self.require_unlocked()
        wanted = str(source_id or "").strip()
        if wanted:
            results = [self.refresh_source(wanted)]
        else:
            results = [self.refresh_source(str(row["id"])) for row in self._repo.list_sources()
                       if self._readable(row)]
        return {"refreshed": results}

    def refresh_source(self, source_id: str) -> dict:
        """刷新单个源；同一源并发调用只真正请求一次。"""
        source = self.require_readable(source_id)
        with self._refresh_guard:
            entry = self._inflight.get(str(source_id))
            if entry is None:
                entry = {"event": threading.Event(), "result": None}
                self._inflight[str(source_id)] = entry
                owner = True
            else:
                owner = False
        if not owner:
            entry["event"].wait(timeout=120)
            result = entry.get("result")
            if result is None:
                return {
                    "source_id": str(source_id),
                    "ok": False,
                    "count": self._catalog_count(str(source_id)),
                    "error": "并发刷新等待超时",
                }
            return dict(result)
        try:
            result = self._do_refresh_source(source)
        except Exception as exc:  # noqa: BLE001 - 单个源失败不能拖垮其他源
            message = exc.message if isinstance(exc, AppError) else str(exc)
            self._repo.mark_source_error(str(source_id), message)
            self._repo.mark_meta_error(str(source_id), message)
            result = {
                "source_id": str(source_id),
                "ok": False,
                "count": self._catalog_count(str(source_id)),
                "error": message,
            }
        finally:
            with self._refresh_guard:
                entry["result"] = result
                self._inflight.pop(str(source_id), None)
                entry["event"].set()
        return dict(result)

    def _catalog_count(self, source_id: str) -> int:
        return self._repo.count_source_rows(source_id)

    def _do_refresh_source(self, source: dict) -> dict:
        source_id = str(source["id"])
        meta = self._repo.get_meta(source_id) or {}
        protocol = str(source.get("protocol") or "appbox")
        token = (
            ""
            if source.get("is_public")
            else (self._source_token(source) or self._default_token())
        )
        url = str(source.get("url") or "")
        if protocol == "native":
            fetched = repository_client.fetch_native_catalog(
                url,
                token,
                etag=str(meta.get("etag") or ""),
                last_modified=str(meta.get("last_modified") or ""),
            )
            if fetched.get("not_modified"):
                self._apply_not_modified(source_id, meta, fetched)
                return {
                    "source_id": source_id,
                    "ok": True,
                    "count": int(meta.get("entry_count") or self._catalog_count(source_id)),
                    "error": "",
                }
            if self._content_unchanged(meta, fetched):
                self._apply_not_modified(source_id, meta, fetched)
                return {
                    "source_id": source_id,
                    "ok": True,
                    "count": int(meta.get("entry_count") or self._catalog_count(source_id)),
                    "error": "",
                }
            items: list[dict] = []
            for item in fetched.get("items") or []:
                extra = dict(item.get("extra") or {})
                download_url = str(extra.get("download_url") or "").strip()
                digest = str(item.get("digest") or "").strip()
                if not download_url and digest:
                    download_url = repository_client.native_package_url(url, digest)
                extra["download_url"] = download_url
                items.append({**item, "extra": extra})
            self._repo.replace_catalog(source_id, items)
            self._repo.upsert_meta(
                source_id,
                fetched_at=time.time(),
                etag=str(fetched.get("etag") or ""),
                last_modified=str(fetched.get("last_modified") or ""),
                content_sha=str(fetched.get("content_sha") or ""),
                entry_count=len(items),
                error="",
            )
            self._repo.mark_source_ok(source_id)
            return {"source_id": source_id, "ok": True, "count": len(items), "error": ""}

        if protocol == "dingtalk":
            if self._dingtalk is None:
                raise AppError(
                    CODE_CONFIG_INVALID,
                    "钉钉集成未启用，无法刷新钉盘仓库源",
                    field="dingtalk",
                )
            auth_id = str(source.get("auth_id") or "").strip()
            if is_wiki_space_type(source.get("space_type")):
                # 知识库根：folder_id 为空就表示列库根（不传 --folder），
                # 不能拿 root_folder_id 兜底（未来接口若给根节点 ID 会破坏语义）。
                start_folder = str(source.get("folder_id") or "").strip()
            else:
                start_folder = str(
                    source.get("folder_id") or source.get("root_folder_id") or ""
                ).strip()
            depth = int(source.get("scan_depth") or 3)
            scanned = self._dingtalk.collect_source_items(
                auth_id,
                start_folder,
                depth=depth,
                space_type=str(source.get("space_type") or ""),
                space_id=str(source.get("space_id") or ""),
            )
            if scanned.get("truncated"):
                raise AppError(
                    CODE_BAD_REQUEST,
                    "钉盘目录扫描未完整（超过目录/文件数量上限或分页未证明），"
                    "已保留旧目录缓存；请缩小目录或降低扫描深度后重试",
                    field="dingtalk",
                )
            items = list(scanned.get("items") or [])
            self._repo.replace_catalog(source_id, items)
            fingerprint = [
                (
                    item.get("app_key"),
                    item.get("version"),
                    (item.get("extra") or {}).get("download_node_id"),
                    (item.get("extra") or {}).get("yml_node_id"),
                    (item.get("extra") or {}).get("zip_size_bytes"),
                )
                for item in items
            ]
            content_sha = hashlib.sha256(
                json.dumps(fingerprint, ensure_ascii=False).encode("utf-8")
            ).hexdigest()
            self._repo.upsert_meta(
                source_id,
                fetched_at=time.time(),
                content_sha=content_sha,
                entry_count=len(items),
                error="",
            )
            self._repo.mark_source_ok(source_id)
            return {
                "source_id": source_id,
                "ok": True,
                "count": len(items),
                "error": "",
                "warnings": list(scanned.get("warnings") or []),
            }

        fetched = repository_client.fetch_appbox_catalog(
            url,
            token,
            etag=str(meta.get("etag") or ""),
            last_modified=str(meta.get("last_modified") or ""),
        )
        if fetched.get("not_modified"):
            self._apply_not_modified(source_id, meta, fetched)
            return {
                "source_id": source_id,
                "ok": True,
                "count": int(meta.get("entry_count") or self._catalog_count(source_id)),
                "error": "",
            }
        if self._content_unchanged(meta, fetched):
            self._apply_not_modified(source_id, meta, fetched)
            return {
                "source_id": source_id,
                "ok": True,
                "count": int(meta.get("entry_count") or self._catalog_count(source_id)),
                "error": "",
            }
        parsed = repository_client.parse_appbox_catalog(fetched.get("content") or "")
        items = []
        for item in parsed:
            extra = {
                **item.get("extra", {}),
                "download_url": repository_client.appbox_download_url(
                    url,
                    str(item["app_key"]),
                    str(item["version"]),
                    item_type=int(item.get("item_type") or 0),
                    init_file=str(item.get("init_file") or ""),
                ),
                "unverified": not bool(item.get("digest")),
            }
            items.append({**item, "extra": extra})
        self._repo.replace_catalog(source_id, items)
        self._repo.upsert_meta(
            source_id,
            fetched_at=time.time(),
            etag=str(fetched.get("etag") or ""),
            last_modified=str(fetched.get("last_modified") or ""),
            content_sha=str(fetched.get("content_sha") or ""),
            entry_count=len(items),
            error="",
        )
        self._repo.mark_source_ok(source_id)
        return {"source_id": source_id, "ok": True, "count": len(items), "error": ""}

    @staticmethod
    def _content_unchanged(meta: dict, fetched: dict) -> bool:
        """没有校验头时比较内容摘要，未变就跳过解析与写库。"""
        if fetched.get("etag") or fetched.get("last_modified") or meta.get("etag") or meta.get("last_modified"):
            return False
        old_sha = str(meta.get("content_sha") or "")
        new_sha = str(fetched.get("content_sha") or "")
        if not old_sha or not new_sha or old_sha != new_sha:
            return False
        return int(meta.get("entry_count") or 0) > 0 or self._catalog_count(
            str(meta.get("source_id") or "")
        ) > 0

    def _apply_not_modified(self, source_id: str, meta: dict, fetched: dict) -> None:
        """304/内容未变：只更新抓取时间与清错误，不覆盖目录、不重新解析。"""
        self._repo.upsert_meta(
            source_id,
            fetched_at=time.time(),
            etag=str(fetched.get("etag") or meta.get("etag") or ""),
            last_modified=str(
                fetched.get("last_modified") or meta.get("last_modified") or ""
            ),
            content_sha=str(fetched.get("content_sha") or meta.get("content_sha") or ""),
            entry_count=int(meta.get("entry_count") or self._catalog_count(source_id)),
            error="",
        )
        self._repo.mark_source_ok(source_id)

    def get_catalog_icon(self, source_id: str, app_key: str, version: str) -> tuple[bytes, str] | None:
        self.require_readable(source_id)
        row = self._repo.get_catalog_item(source_id, app_key, version)
        return catalog_icon(str((row or {}).get("icon") or ""))

    def list_catalog(
        self,
        *,
        q: str = "",
        category: str = "",
        source_id: str = "",
        page: int = 1,
        page_size: int = 100,
        grouped: bool = False,
        refresh: bool = False,
    ) -> dict:
        self.require_unlocked()
        wanted_source = str(source_id or "").strip()
        if wanted_source:
            self.require_readable(wanted_source)
        if refresh:
            self.refresh(wanted_source)
        page_number = max(1, int(page or 1))
        page_limit = max(1, min(int(page_size or 100), 500))
        readable_sources = [row for row in self._repo.list_sources() if self._readable(row)]
        sources_by_id = {str(row["id"]): row for row in readable_sources}
        readable_ids = list(sources_by_id)
        rows = self._repo.list_catalog(
            source_ids=readable_ids,
            q=q,
            category=category,
            source_id=wanted_source,
            page=page_number,
            page_size=page_limit,
            grouped=grouped,
            only_enabled=True,
        )
        filters = dict(source_ids=readable_ids, q=q, category=category, source_id=wanted_source)
        version_total = self._repo.count_catalog(**filters)
        total = self._repo.count_catalog(**filters, grouped=True) if grouped else version_total
        items = []
        for row in rows:
            source = str(row.get("source_id") or "")
            app_key = str(row.get("app_key") or "")
            version = str(row.get("version") or "")
            app_id = AppService.catalog_app_id(source, app_key)
            install_id = self._repo.find_installed(source, app_id, version)
            transfer_id = self._repo.find_transfer(source, app_key, version)
            items.append(
                catalog_item_view(
                    row,
                    installed=bool(install_id),
                    install_id=install_id,
                    transfer_id=transfer_id,
                    source=sources_by_id.get(source),
                )
            )
            if install_id:
                items[-1]["app_id"] = app_id
        sources_summary = []
        for row in readable_sources:
            meta = self._repo.get_meta(str(row["id"]))
            sources_summary.append(source_summary_view(row, meta))
        return {
            "unlocked": True,
            "sources": sources_summary,
            "items": items,
            "categories": self._repo.list_categories(readable_ids),
            "total": total,
            **({"version_total": version_total} if grouped else {}),
        }

    # ------------------------------------------------------------- 配置导入/导出

    def export_config(self, include_secrets: bool = False) -> dict:
        return {"text": self._serialize_config(include_secrets=include_secrets)}

    def _serialize_config(self, *, include_secrets: bool, explicit_empty: bool = False) -> str:
        sources = []
        for row in self._repo.list_sources():
            item: dict[str, Any] = {
                "id": str(row["id"]),
                "name": str(row.get("name") or ""),
                "url": str(row.get("url") or ""),
                "protocol": str(row.get("protocol") or "appbox"),
                "enabled": bool(row.get("enabled")),
                "is_public": bool(row.get("is_public")),
            }
            if str(row.get("protocol") or "appbox") == "dingtalk":
                item.update(
                    {
                        "auth_id": str(row.get("auth_id") or ""),
                        "space_id": str(row.get("space_id") or ""),
                        "space_type": str(row.get("space_type") or ""),
                        "space_name": str(row.get("space_name") or ""),
                        "root_folder_id": str(row.get("root_folder_id") or ""),
                        "folder_id": str(row.get("folder_id") or ""),
                        "folder_path": str(row.get("folder_path") or ""),
                        "scan_depth": int(row.get("scan_depth") or 3),
                    }
                )
            elif include_secrets and not row.get("is_public"):
                token = self._source_token(row)
                write_token = self._source_write_token(row)
                if token or explicit_empty:
                    item["token"] = token
                if write_token or explicit_empty:
                    item["write_token"] = write_token
            sources.append(item)
        payload: dict[str, Any] = {"format": CONFIG_FORMAT, "sources": sources}
        if include_secrets:
            default_token = self._default_token()
            if default_token or explicit_empty:
                payload["default_token"] = default_token
        return json.dumps(payload, ensure_ascii=False, indent=2)

    def preview_config(self, text: str) -> dict:
        parsed = repository_client.parse_config_text(text)
        existing_rows = {str(row["id"]): row for row in self._repo.list_sources()}
        incoming = {str(item["id"]): item for item in parsed["sources"]}
        added = [sid for sid in incoming if sid not in existing_rows]
        removed = [sid for sid in existing_rows if sid not in incoming]
        updated: list[str] = []
        token_changes: list[dict] = []
        warnings: list[str] = []

        for source_id, item in incoming.items():
            existing = existing_rows.get(source_id)
            changed = existing is None
            if existing is not None:
                old_public = {
                    "name": str(existing.get("name") or ""),
                    "url": str(existing.get("url") or ""),
                    "protocol": str(existing.get("protocol") or "appbox"),
                    "enabled": bool(existing.get("enabled")),
                    "is_public": bool(existing.get("is_public")),
                    "auth_id": str(existing.get("auth_id") or ""),
                    "space_id": str(existing.get("space_id") or ""),
                    "space_type": normalize_space_type(existing.get("space_type")),
                    "root_folder_id": str(existing.get("root_folder_id") or ""),
                    "folder_id": str(existing.get("folder_id") or ""),
                    "folder_path": str(existing.get("folder_path") or ""),
                    "scan_depth": int(existing.get("scan_depth") or 3),
                }
                new_public = {
                    "name": item["name"],
                    "url": item["url"],
                    "protocol": item["protocol"],
                    "enabled": bool(item["enabled"]),
                    "is_public": bool(item["is_public"]),
                    "auth_id": str(item.get("auth_id") or ""),
                    "space_id": str(item.get("space_id") or ""),
                    "space_type": normalize_space_type(item.get("space_type")),
                    "root_folder_id": str(item.get("root_folder_id") or ""),
                    "folder_id": str(item.get("folder_id") or ""),
                    "folder_path": str(item.get("folder_path") or ""),
                    "scan_depth": int(item.get("scan_depth") or 3),
                }
                if old_public != new_public:
                    changed = True
            if item.get("protocol") == "dingtalk" and self._dingtalk is not None:
                auth_id = str(item.get("auth_id") or "")
                try:
                    self._dingtalk.get_account_meta(auth_id)
                except AppError:
                    warnings.append(
                        f"钉盘源 {source_id} 引用的钉钉授权（{auth_id}）在本机不存在，导入后需重新授权并更新该源"
                    )
            if item.get("has_token"):
                current = self._source_token(existing) if existing else ""
                desired = str(item.get("token") or "")
                action = "set" if desired and desired != current else (
                    "clear" if not desired and current else "unchanged"
                )
                if action != "unchanged":
                    token_changes.append(
                        {"source_id": source_id, "field": "token", "action": action}
                    )
                    changed = True
            if item.get("has_write_token"):
                current = self._source_write_token(existing) if existing else ""
                desired = str(item.get("write_token") or "")
                action = "set" if desired and desired != current else (
                    "clear" if not desired and current else "unchanged"
                )
                if action != "unchanged":
                    token_changes.append(
                        {"source_id": source_id, "field": "write_token", "action": action}
                    )
                    changed = True
            if changed and existing is not None:
                updated.append(source_id)

        if parsed.get("has_default_token"):
            current = self._default_token()
            desired = str(parsed.get("default_token") or "")
            action = "set" if desired and desired != current else (
                "clear" if not desired and current else "unchanged"
            )
            if action != "unchanged":
                token_changes.append(
                    {"source_id": "", "field": "default_token", "action": action}
                )
        if removed:
            warnings.append("被移除的源会暂停其未完成的下载任务；已安装的应用不受影响")
        new_sources_no_token = [
            sid
            for sid, item in incoming.items()
            if sid not in existing_rows
            and item.get("protocol") != "dingtalk"
            and not item.get("has_token")
            and not item.get("is_public")
        ]
        if new_sources_no_token:
            warnings.append(
                "新增源未带令牌，将沿用本机默认仓库令牌（如有）："
                + "、".join(new_sources_no_token)
            )
        return {
            "added": added,
            "updated": updated,
            "removed": removed,
            "token_changes": token_changes,
            "warnings": warnings,
        }

    def import_config(self, text: str, *, confirm: bool = False) -> dict:
        if confirm is not True:
            return self.preview_config(text)
        parsed = repository_client.parse_config_text(text)
        return self._apply_parsed_config(parsed, save_backup=True)

    def restore_config(self) -> dict:
        backup_text = self._credentials.get(CONFIG_BACKUP_REF) or ""
        if not backup_text:
            raise AppError(
                CODE_CONFIG_INVALID, "没有可恢复的配置备份", field="config-backup"
            )
        try:
            parsed = repository_client.parse_config_text(backup_text)
        except AppError as exc:
            raise AppError(
                CODE_CONFIG_INVALID, f"配置备份损坏：{exc.message}", field="config-backup"
            ) from exc
        return self._apply_parsed_config(parsed, save_backup=False)

    def _apply_parsed_config(self, parsed: dict, *, save_backup: bool) -> dict:
        if save_backup:
            # 备份要能完整还原（包括“原来没有令牌”），因此显式写出空字符串，
            # 否则恢复时会把后来新加的令牌继续留在本机。
            backup = self._serialize_config(include_secrets=True, explicit_empty=True)
            self._credentials.set(CONFIG_BACKUP_REF, backup)
        existing_rows = {str(row["id"]): row for row in self._repo.list_sources()}
        new_rows: list[dict] = []
        incoming_ids: set[str] = set()
        cred_sets: dict[str, str] = {}
        cred_deletes: set[str] = set()
        for item in parsed["sources"]:
            source_id = str(item["id"])
            incoming_ids.add(source_id)
            existing = existing_rows.get(source_id)
            protocol = str(item["protocol"])
            if protocol == "dingtalk":
                old_refs = {
                    str(existing.get("read_token_ref") or "") if existing else "",
                    str(existing.get("write_token_ref") or "") if existing else "",
                    f"source-{source_id}",
                    f"source-{source_id}-write",
                }
                for ref in old_refs:
                    if ref:
                        cred_sets.pop(ref, None)
                        cred_deletes.add(ref)
                read_ref = ""
                write_ref = ""
                has_write = 0
            elif item.get("has_token"):
                token_value = str(item.get("token") or "")
                if token_value:
                    cred_deletes.discard(f"source-{source_id}")
                    cred_sets[f"source-{source_id}"] = token_value
                    read_ref = f"source-{source_id}"
                else:
                    cred_sets.pop(f"source-{source_id}", None)
                    cred_deletes.add(f"source-{source_id}")
                    read_ref = ""
            elif existing:
                read_ref = str(existing.get("read_token_ref") or "")
                if not read_ref and self._credentials.get(f"source-{source_id}"):
                    read_ref = f"source-{source_id}"
            else:
                read_ref = ""

            if protocol != "dingtalk":
                if item.get("has_write_token"):
                    write_value = str(item.get("write_token") or "")
                    if write_value:
                        cred_deletes.discard(f"source-{source_id}-write")
                        cred_sets[f"source-{source_id}-write"] = write_value
                        write_ref = f"source-{source_id}-write"
                        has_write = 1
                    else:
                        cred_sets.pop(f"source-{source_id}-write", None)
                        cred_deletes.add(f"source-{source_id}-write")
                        write_ref = ""
                        has_write = 0
                elif existing:
                    write_ref = str(existing.get("write_token_ref") or "")
                    has_write = int(existing.get("has_write") or 0)
                else:
                    write_ref = ""
                    has_write = 0

            new_rows.append(
                {
                    "id": source_id,
                    "name": str(item["name"]),
                    "url": str(item["url"]),
                    "protocol": protocol,
                    "is_public": bool(item["is_public"]),
                    "read_token_ref": read_ref,
                    "write_token_ref": write_ref,
                    "has_write": has_write,
                    "auth_id": str(item.get("auth_id") or ""),
                    "space_id": str(item.get("space_id") or ""),
                    "space_type": normalize_space_type(item.get("space_type")),
                    "space_name": str(item.get("space_name") or ""),
                    "root_folder_id": str(item.get("root_folder_id") or ""),
                    "folder_id": str(item.get("folder_id") or ""),
                    "folder_path": str(item.get("folder_path") or ""),
                    "scan_depth": int(item.get("scan_depth") or 3),
                    "enabled": bool(item["enabled"]),
                }
            )
        removed = [sid for sid in existing_rows if sid not in incoming_ids]
        replaced_removed = self._repo.replace_sources(new_rows)
        for source_id in sorted(set(removed) | set(replaced_removed)):
            old = existing_rows.get(source_id) or {}
            for ref in {
                str(old.get("read_token_ref") or ""),
                str(old.get("write_token_ref") or ""),
                f"source-{source_id}",
                f"source-{source_id}-write",
            }:
                if ref:
                    cred_sets.pop(ref, None)
                    cred_deletes.add(ref)
        for ref in sorted(cred_deletes):
            self._credentials.delete(ref)
        for ref, value in cred_sets.items():
            self._credentials.set(ref, value)
        if parsed.get("has_default_token"):
            self._credentials.set(
                DEFAULT_TOKEN_REF, str(parsed.get("default_token") or "")
            )
        active_ids = [row["id"] for row in new_rows if row.get("enabled")]
        self._repo.pause_transfers_for_invalid_sources(active_ids)
        return self.settings()

    # ------------------------------------------------------------- 给传输服务

    def list_sources_raw(self) -> list[dict]:
        return self._repo.list_sources()

    def get_source_raw(self, source_id: str) -> dict | None:
        return self._repo.get_source(source_id)

    def source_auth_token(self, source_id: str, download_url: str = "") -> str:
        """下载/请求某源时应携带的令牌；公开旧源匿名读取，不发送令牌。"""
        source = self._repo.get_source(str(source_id))
        if source is None:
            return ""
        if str(source.get("protocol") or "appbox").strip().lower() == "dingtalk":
            return ""
        if source.get("is_public"):
            return ""
        if download_url and (not http_origin(download_url) or http_origin(download_url) != http_origin(source["url"])):
            return ""
        return self._source_token(source) or self._default_token()

    def add_manual_item(self, payload: dict) -> dict:
        """登记一个人工维护的 HTTP(S) 包直链，供仓库列表直接下载。"""
        self.require_unlocked()
        if not isinstance(payload, dict):
            raise AppError(CODE_BAD_REQUEST, "条目必须是对象", field="item")
        source_id = str(payload.get("source_id") or "").strip()
        source = self.require_readable(source_id)
        if str(source.get("protocol") or "appbox").strip().lower() == "dingtalk":
            raise AppError(
                CODE_BAD_REQUEST,
                "钉盘源不支持手动登记直链条目，请把应用包放到所选钉盘文件夹中",
                field="source_id",
            )
        app_key = str(payload.get("app_key") or "").strip()
        version = str(payload.get("version") or "").strip()
        name = str(payload.get("name") or app_key).strip()
        download_url = str(payload.get("download_url") or "").strip()
        if not app_key or not version or not name:
            raise AppError(CODE_BAD_REQUEST, "标识、名称和版本不能为空", field="item")
        origin = http_origin(download_url)
        if not origin:
            raise AppError(CODE_BAD_REQUEST, "下载地址必须是完整的 HTTP(S) URL", field="download_url")
        if origin != http_origin(source["url"]) or not urlsplit(download_url).path.lower().endswith(".zip"):
            raise AppError(CODE_BAD_REQUEST, "手动条目须为仓库同源的 ZIP 直链", field="download_url")
        digest = str(payload.get("digest") or "").strip()
        if digest and not re.fullmatch(r"[a-fA-F0-9]{64}", digest):
            raise AppError(CODE_BAD_REQUEST, "摘要必须是 64 位 SHA-256", field="digest")
        row = {
            "app_key": app_key, "version": version, "name": name,
            "category": str(payload.get("category") or "手动添加").strip(),
            "description": str(payload.get("description") or "手动登记的下载条目").strip(),
            "init_file": str(payload.get("init_file") or "").strip(),
            "item_type": 3, "size_text": str(payload.get("size_text") or ""),
            "digest": digest,
            "extra": {"download_url": download_url, "manual": True},
        }
        if not self._repo.upsert_catalog_item(source_id, row):
            raise AppError(CODE_BAD_REQUEST, "不能覆盖远端目录条目", field="app_key")
        return {"source_id": source_id, "app_key": app_key, "version": version, "name": name}

    def remove_manual_item(self, payload: dict) -> dict:
        """只移除本机登记，不动远端清单、下载任务或已安装文件。"""
        self.require_unlocked()
        key = {k: str(payload.get(k) or "").strip() for k in ("source_id", "app_key", "version")}
        if not all(key.values()):
            raise AppError(CODE_BAD_REQUEST, "请选择仓库、应用标识和版本", field="item")
        self.require_readable(key["source_id"])
        if not self._repo.delete_manual_item(**key):
            raise AppError(CODE_NOT_FOUND, "未找到手动条目，远端条目不能移除", field="item")
        return {**key, "removed": True}

    def get_catalog_item(self, source_id: str, app_key: str, version: str) -> dict | None:
        return self._repo.get_catalog_item(source_id, app_key, version)

    def resolve_download(
        self,
        source_id: str,
        app_key: str,
        version: str,
        *,
        url: str = "",
        init_file: str = "",
        item_type: int | None = None,
    ) -> dict:
        """解析下载地址与元数据；禁用源或未解锁时抛 CODE_REPO_LOCKED。"""
        self.require_unlocked()
        source = self.require_readable(str(source_id))
        protocol = str(source.get("protocol") or "appbox").strip().lower()
        row = self._repo.get_catalog_item(str(source_id), str(app_key), str(version)) or {}
        extra = dict(row.get("extra") or {})
        actual_type = (
            int(item_type)
            if item_type is not None
            else int(row.get("item_type") or 0)
        )
        actual_init = (
            str(init_file or "").strip()
            or str(row.get("init_file") or "").strip()
            or str(extra.get("filename") or "").strip()
        )
        if actual_init:
            # 入口路径（无论来自请求还是目录缓存）必须是包内相对路径：
            # 拒绝 `..`、绝对路径与盘符，防本地/远端源把下载引向源目录之外的文件。
            normalized_init = actual_init.replace("\\", "/").strip()
            if (
                not normalized_init
                or normalized_init.startswith("/")
                or (len(normalized_init) > 1 and normalized_init[1] == ":")
                or ".." in normalized_init.split("/")
            ):
                raise AppError(
                    CODE_BAD_REQUEST,
                    f"init_file 必须是包内相对路径：{actual_init}",
                    field="init_file",
                )
            actual_init = normalized_init
        actual_url = str(url or "").strip()
        size_bytes = int(extra.get("size_bytes") or extra.get("zip_size_bytes") or 0)
        download_headers: dict[str, str] = {}
        if protocol == "dingtalk":
            if actual_url:
                raise AppError(
                    CODE_BAD_REQUEST,
                    "钉盘源由授权与文件节点解析下载地址，不接受自定义 URL",
                    field="url",
                )
            node_id = str(extra.get("download_node_id") or "").strip()
            if not node_id:
                raise AppError(
                    CODE_NOT_FOUND,
                    f"钉盘条目缺少文件节点，请刷新目录后重试：{app_key} {version}",
                    field="download_node_id",
                )
            if self._dingtalk is None:
                raise AppError(
                    CODE_CONFIG_INVALID,
                    "钉钉集成未启用，无法下载钉盘仓库条目",
                    field="dingtalk",
                )
            resolved = self._dingtalk.download_url(
                str(source.get("auth_id") or ""), node_id
            )
            actual_url = str(resolved.get("url") or "")
            if not actual_url.lower().startswith(("http://", "https://")):
                raise AppError(
                    CODE_BAD_REQUEST,
                    "钉钉返回的下载地址不是 HTTP(S)，已拒绝",
                    field="url",
                )
            if not size_bytes and resolved.get("file_size"):
                size_bytes = int(resolved.get("file_size") or 0)
            raw_headers = resolved.get("headers")
            if isinstance(raw_headers, dict):
                download_headers = {
                    str(key): str(value)
                    for key, value in raw_headers.items()
                    if str(key).strip() and str(value)
                }
        elif extra.get("manual") and actual_url and actual_url != extra.get("download_url"):
            raise AppError(CODE_BAD_REQUEST, "手动条目只能下载已登记的 ZIP 地址", field="url")
        if not actual_url and protocol != "dingtalk":
            actual_url = str(extra.get("download_url") or "").strip()
        if not actual_url and protocol != "dingtalk":
            if str(source.get("protocol") or "appbox") == "native":
                digest = str(row.get("digest") or "").strip()
                if digest:
                    actual_url = repository_client.native_package_url(
                        str(source.get("url") or ""), digest
                    )
            else:
                actual_url = repository_client.appbox_download_url(
                    str(source.get("url") or ""),
                    str(app_key),
                    str(version),
                    item_type=actual_type,
                    init_file=actual_init,
                )
        if not actual_url:
            raise AppError(
                CODE_BAD_REQUEST,
                f"无法解析下载地址：{app_key} {version}",
                field="url",
            )
        # HTTP(S) 源只能返回 HTTP(S) 下载地址：防被篡改的目录把 file:// 或本机路径
        # 塞进下载 URL，借「下载」读本机文件。本地目录源（file:// 或路径）仍允许本地地址。
        source_url = str(source.get("url") or "").strip()
        if source_url.lower().startswith(("http://", "https://")) and not actual_url.lower().startswith(
            ("http://", "https://")
        ):
            raise AppError(
                CODE_BAD_REQUEST,
                f"HTTP 源返回了非 HTTP(S) 下载地址，已拒绝：{actual_url}",
                field="url",
            )
        return {
            "url": actual_url,
            "init_file": actual_init,
            "item_type": actual_type,
            "digest": str(row.get("digest") or ""),
            "size_bytes": size_bytes,
            "name": str(row.get("name") or app_key),
            "source_url": str(source.get("url") or ""),
            "headers": download_headers,
        }

    # ------------------------------------------------------------- 钉盘授权与仓库源管理

    def _require_dingtalk(self):
        if self._dingtalk is None:
            raise AppError(
                CODE_CONFIG_INVALID,
                "钉钉集成未启用",
                field="dingtalk",
            )
        return self._dingtalk

    def _auth_source_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for row in self._repo.list_sources():
            auth_id = str(row.get("auth_id") or "").strip()
            if auth_id:
                counts[auth_id] = counts.get(auth_id, 0) + 1
        return counts

    @staticmethod
    def _account_public_view(account: dict, counts: dict[str, int]) -> dict:
        view = {
            "id": str(account.get("id") or ""),
            "corp_id": str(account.get("corp_id") or ""),
            "corp_name": str(account.get("corp_name") or ""),
            "user_id": str(account.get("user_id") or ""),
            "user_name": str(account.get("user_name") or ""),
            "client_id": str(account.get("client_id") or ""),
            "status": str(account.get("status") or ""),
            "last_error": str(account.get("last_error") or ""),
            "last_checked_at": account.get("last_checked_at"),
            "created_at": float(account.get("created_at") or 0.0),
            "updated_at": float(account.get("updated_at") or 0.0),
        }
        view["source_count"] = int(counts.get(str(view.get("id") or ""), 0))
        view["display_name"] = (
            str(view.get("user_name") or "")
            or str(view.get("corp_name") or "")
            or str(view.get("id") or "")
        )
        return view

    def dingtalk_accounts(self) -> dict:
        """授权列表（含 dws 可用性、账号状态与关联仓库源数量）。"""
        service = self._require_dingtalk()
        accounts = service.list_accounts(check=True)
        counts = self._auth_source_counts()
        return {
            "settings": service.settings(),
            "accounts": [self._account_public_view(account, counts) for account in accounts],
        }

    def update_dingtalk_settings(self, payload: dict) -> dict:
        service = self._require_dingtalk()
        service.update_settings(payload)
        return self.dingtalk_accounts()

    def start_dingtalk_login(self, payload: dict | None = None) -> dict:
        service = self._require_dingtalk()
        target = str((payload or {}).get("account_id") or "").strip()
        if target:
            service.get_account_meta(target)
        return service.start_login(target_account_id=target)

    def dingtalk_login_status(self, session_id: str) -> dict:
        service = self._require_dingtalk()
        result = service.login_status(session_id)
        if result.get("status") == "success" and isinstance(result.get("account"), dict):
            result["account"] = self._account_public_view(
                result["account"], self._auth_source_counts()
            )
        return result

    def cancel_dingtalk_login(self, session_id: str) -> dict:
        return self._require_dingtalk().cancel_login(session_id)

    def delete_dingtalk_account(self, account_id: str) -> dict:
        service = self._require_dingtalk()
        account = service.get_account_meta(account_id)
        linked = [
            str(row["id"])
            for row in self._repo.list_sources()
            if str(row.get("auth_id") or "") == str(account["id"])
        ]
        if linked:
            raise AppError(
                CODE_BAD_REQUEST,
                f"该钉钉授权仍被 {len(linked)} 个仓库源引用（{'、'.join(linked)}），请先删除关联仓库源",
                field="account_id",
            )
        return service.delete_account(str(account["id"]))

    def dingtalk_spaces(self, account_id: str) -> dict:
        """列出某授权可见的钉盘空间、可读性与已加入仓库源的情况。"""
        service = self._require_dingtalk()
        result = service.list_spaces(account_id)
        sources = self._repo.list_sources()
        for space in result.get("spaces") or []:
            space_id = str(space.get("space_id") or "")
            space_is_wiki = is_wiki_space_type(space.get("space_type"))
            root_id = str(space.get("root_folder_id") or "")
            matched = [
                row
                for row in sources
                if str(row.get("protocol") or "") == "dingtalk"
                and str(row.get("auth_id") or "") == account_id
                and str(row.get("space_id") or "") == space_id
                # 旧数据的 space_type='' 按钉盘处理；用“是否知识库”比较可兼容历史行。
                and is_wiki_space_type(row.get("space_type")) == space_is_wiki
            ]
            space["source_count"] = len(matched)
            roots = [
                str(row["id"])
                for row in matched
                if str(row.get("folder_id") or row.get("root_folder_id") or "") == root_id
            ]
            space["root_source_id"] = roots[0] if roots else ""
        return result

    def dingtalk_folders(
        self,
        account_id: str,
        folder_id: str,
        *,
        space_id: str = "",
        space_type: str = "",
    ) -> dict:
        return self._require_dingtalk().list_folders(
            account_id,
            folder_id,
            space_id=space_id,
            space_type=space_type,
        )

    @staticmethod
    def _generate_dingtalk_source_id(
        space_id: str,
        folder_id: str,
        root_folder_id: str,
        name: str,
        taken: set[str],
    ) -> str:
        slug = re.sub(r"[^A-Za-z0-9._-]+", "-", str(name or "")).strip("-._").lower()
        base = slug[:34] if slug else ""
        if not base or base.isdigit():
            base = f"dingtalk-{space_id or 'space'}"
        if folder_id and folder_id != root_folder_id:
            base = f"{base}-{hashlib.sha1(folder_id.encode('utf-8')).hexdigest()[:6]}"
        base = base[:40]
        candidate = base
        suffix = 2
        while candidate in taken:
            candidate = f"{base}-{suffix}"
            suffix += 1
        return candidate

    def dingtalk_add_sources(self, account_id: str, payload: dict) -> dict:
        """把选中的钉盘空间/子目录加入仓库源列表（重复项返回 duplicates）。"""
        service = self._require_dingtalk()
        account = service.get_account_meta(account_id)
        if not isinstance(payload, dict):
            raise AppError(CODE_BAD_REQUEST, "参数必须是对象", field="items")
        items = payload.get("items")
        if items is None and payload.get("space_id"):
            items = [payload]
        if not isinstance(items, list) or not items:
            raise AppError(CODE_BAD_REQUEST, "请至少选择一个钉盘空间或目录", field="items")
        spaces_result = service.list_spaces(account["id"])
        spaces_by_id = {
            str(space.get("space_id") or ""): space
            for space in spaces_result.get("spaces") or []
        }
        existing_sources = self._repo.list_sources()
        used_ids = {str(row["id"]) for row in existing_sources}
        duplicates: list[str] = []
        new_rows: list[dict] = []
        for index, raw in enumerate(items, start=1):
            if not isinstance(raw, dict):
                raise AppError(CODE_BAD_REQUEST, f"第 {index} 项必须是对象", field="items")
            space_id = str(raw.get("space_id") or "").strip()
            space = spaces_by_id.get(space_id)
            if space is None:
                raise AppError(
                    CODE_NOT_FOUND,
                    f"钉盘空间/知识库不存在或当前授权不可见：{space_id}",
                    field="space_id",
                )
            if not space.get("readable"):
                raise AppError(
                    CODE_REPO_AUTH,
                    f"当前授权无权访问空间「{space.get('space_name') or space_id}」："
                    f"{space.get('error') or '无权限'}",
                    field="space_id",
                )
            space_type = normalize_space_type(space.get("space_type") or raw.get("space_type"))
            is_wiki = is_wiki_space_type(space_type)
            root_folder_id = str(space.get("root_folder_id") or "")
            space_name = str(space.get("space_name") or space_id)
            folder_id = str(raw.get("folder_id") or "").strip()
            if not is_wiki and not folder_id:
                # 钉盘空间根有明确 rootFolderId；知识库根没有，空 folder_id 本身就是库根。
                folder_id = root_folder_id
            folder_path = str(raw.get("folder_path") or "").strip().strip("/")
            folder_path_given = bool(folder_path)
            folder_name = str(raw.get("folder_name") or "").strip()
            if is_wiki:
                if not space_id:
                    raise AppError(
                        CODE_BAD_REQUEST,
                        f"知识库空间缺少 workspaceId：{space_name}",
                        field="space_id",
                    )
            elif not root_folder_id and not folder_id:
                raise AppError(
                    CODE_BAD_REQUEST,
                    f"钉盘空间缺少根目录 ID：{space_name}",
                    field="folder_id",
                )
            # 知识库的 root_folder_id 可能为空：只有选择子目录节点时才 inspect；
            # 如果服务端给了 rootFolderId 且与 folder_id 相同，也视为库根。
            needs_inspect = bool(folder_id) and (
                (is_wiki and not (root_folder_id and folder_id == root_folder_id))
                or (not is_wiki and folder_id != root_folder_id)
            )
            if needs_inspect:
                info = service.inspect_node(account["id"], folder_id)
                if not is_wiki:
                    # 钉盘节点的 spaceId 可直接与所选空间比较；知识库节点的
                    # drive +inspect 返回的是钉盘侧数字 spaceId（不是 workspaceId），
                    # 不能拿来比较，下面改用 wiki node list 验证归属。
                    info_space = str(
                        info.get("spaceId")
                        or info.get("workspaceId")
                        or info.get("ws")
                        or ""
                    ).strip()
                    if info_space and space_id and info_space != space_id:
                        raise AppError(
                            CODE_BAD_REQUEST,
                            "所选目录不属于该钉盘空间或知识库",
                            field="folder_id",
                        )
                # wiki inspect 返回小写 nodeType（folder/file），可能没有大写 type。
                info_type = str(
                    info.get("nodeType") or info.get("type") or ""
                ).strip().upper()
                info_id = str(
                    info.get("fileId")
                    or info.get("nodeId")
                    or info.get("dentryUuid")
                    or ""
                ).strip()
                if info_type != "FOLDER" or (info_id and info_id != folder_id):
                    raise AppError(
                        CODE_BAD_REQUEST,
                        "所选节点不是文件夹或无法确认目录信息",
                        field="folder_id",
                    )
                if is_wiki:
                    # 用 wiki node list --workspace <id> --folder <nodeId> 验证节点
                    # 确实属于当前知识库且可读；空目录返回空列表也算通过。
                    service.list_folders(
                        account["id"],
                        folder_id,
                        space_id=space_id,
                        space_type=space_type,
                    )
                # wiki 的 drive +inspect 名称可能是钉盘数字名，仅在调用方没给名称时兜底；
                # 正常路径应优先使用前端传入的 folder_name / folder_path。
                if not folder_name:
                    folder_name = str(info.get("name") or "")
                if not folder_path:
                    folder_path = folder_name
            duplicate = next(
                (
                    row
                    for row in existing_sources
                    if str(row.get("protocol") or "") == "dingtalk"
                    and str(row.get("auth_id") or "") == account["id"]
                    and str(row.get("space_id") or "") == space_id
                    and is_wiki_space_type(row.get("space_type")) == is_wiki
                    and (
                        str(row.get("folder_id") or "").strip()
                        if is_wiki
                        else str(row.get("folder_id") or row.get("root_folder_id") or "").strip()
                    )
                    == (folder_id if is_wiki else (folder_id or root_folder_id))
                ),
                None,
            )
            if duplicate is not None:
                duplicates.append(str(duplicate["id"]))
                continue
            # 钉盘子目录必须显式给完整 folder_path（展示/定位一致）；
            # 知识库根节点没有 rootFolderId，允许只凭 workspaceId 或节点自带的名称降级。
            if not is_wiki and folder_id != root_folder_id and not folder_path_given:
                raise AppError(
                    CODE_BAD_REQUEST,
                    f"新增子目录仓库源需要提供从空间根开始的 folder_path：{folder_name or folder_id}",
                    field="folder_path",
                )
            display_name = (
                str(raw.get("name") or "").strip()
                or (f"{space_name}/{folder_path}" if folder_path else space_name)
            )
            scan_depth = self._parse_scan_depth(raw.get("scan_depth"), 3)
            source_id = self._generate_dingtalk_source_id(
                space_id, folder_id, root_folder_id, display_name, used_ids
            )
            used_ids.add(source_id)
            row = {
                "id": source_id,
                "name": display_name,
                "url": f"dingtalk://{space_id or root_folder_id}/{folder_id}",
                "protocol": "dingtalk",
                "is_public": False,
                "read_token_ref": "",
                "write_token_ref": "",
                "has_write": 0,
                "auth_id": account["id"],
                "space_id": space_id,
                "space_type": space_type,
                "space_name": space_name,
                "root_folder_id": root_folder_id,
                "folder_id": folder_id,
                "folder_path": folder_path,
                "scan_depth": scan_depth,
                "enabled": True,
            }
            new_rows.append(row)
            existing_sources.append(row)
        added: list[dict] = []
        if new_rows:
            # 全部校验通过后一次性事务写入，避免批量添加中途失败留下半份源。
            # 写入前重读一次最新源：期间别处新增的同空间/同目录按重复处理，ID 冲突则改名。
            latest = self._repo.list_sources()
            latest_ids = {str(row["id"]) for row in latest}
            insertable: list[dict] = []
            for row in new_rows:
                duplicate = next(
                    (
                        existing
                        for existing in latest
                        if str(existing.get("protocol") or "") == "dingtalk"
                        and str(existing.get("auth_id") or "") == row["auth_id"]
                        and str(existing.get("space_id") or "") == row["space_id"]
                        and is_wiki_space_type(existing.get("space_type"))
                        == is_wiki_space_type(row.get("space_type"))
                        and (
                            str(existing.get("folder_id") or "").strip()
                            if is_wiki_space_type(existing.get("space_type"))
                            else str(
                                existing.get("folder_id") or existing.get("root_folder_id") or ""
                            ).strip()
                        )
                        == (
                            str(row.get("folder_id") or "").strip()
                            if is_wiki_space_type(row.get("space_type"))
                            else str(row.get("folder_id") or row.get("root_folder_id") or "").strip()
                        )
                    ),
                    None,
                )
                if duplicate is not None:
                    duplicates.append(str(duplicate["id"]))
                    continue
                candidate_id = str(row["id"])
                if candidate_id in latest_ids:
                    suffix = 2
                    while f"{candidate_id}-{suffix}" in latest_ids:
                        suffix += 1
                    candidate_id = f"{candidate_id}-{suffix}"
                    row = {**row, "id": candidate_id}
                latest_ids.add(candidate_id)
                insertable.append(row)
                added.append(source_public_view(row, entry_count=0))
            self._repo.insert_sources(insertable)
        return {
            "added": added,
            "duplicates": duplicates,
            "settings": self.settings(),
        }


__all__ = ["RepositoryService", "CONFIG_BACKUP_REF", "DEFAULT_TOKEN_REF"]
