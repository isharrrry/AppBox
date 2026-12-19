"""仓库（P4）：源设置、解锁规则、目录缓存刷新、配置导入导出与恢复。

构造约定：`RepositoryService(store, credentials, paths)`。
所有会发起外网请求的端点先过 `require_unlocked()`；配置/设置/预览不受锁限制。
"""

from __future__ import annotations

import json
import re
import threading
import time
from typing import Any
from urllib.parse import urlsplit

from apphub.application.shared.urls import http_origin

from apphub_apps_lib.apps.usecase import AppService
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
    CODE_REPO_LOCKED,
    AppError,
)

CONFIG_FORMAT = "apphub-config-v1"
CONFIG_BACKUP_REF = "config-backup"
DEFAULT_TOKEN_REF = "repo-default"


class RepositoryService:
    def __init__(self, store, credentials, paths) -> None:
        self._store = store
        self._credentials = credentials
        self._paths = paths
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
                "请先启用仓库，私有源需设置读令牌，公开源请明确勾选匿名访问",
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

        if "token" in payload and payload.get("token") is not None:
            self._credentials.set(DEFAULT_TOKEN_REF, str(payload.get("token") or ""))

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
                url = str(raw.get("url") or "").strip()
                if not url:
                    raise AppError(CODE_BAD_REQUEST, f"第 {index} 个源缺少 url", field="url")
                source_id = str(raw.get("id") or "").strip()
                if not source_id:
                    source_id = self._generate_source_id(
                        str(raw.get("name") or url), url, used_ids
                    )
                base_id = source_id
                suffix = 2
                while source_id in used_ids:
                    source_id = f"{base_id}-{suffix}"
                    suffix += 1
                used_ids.add(source_id)
                existing = existing_rows.get(source_id)
                protocol = str(
                    raw.get("protocol")
                    or (existing.get("protocol") if existing else "appbox")
                    or "appbox"
                ).strip().lower()
                if protocol not in ("appbox", "native"):
                    raise AppError(
                        CODE_BAD_REQUEST,
                        f"源 {source_id} 的协议不支持：{protocol}",
                        field="protocol",
                    )
                name = str(
                    raw.get("name")
                    or (existing.get("name") if existing else "")
                    or source_id
                ).strip()
                enabled = bool(
                    raw.get("enabled", existing.get("enabled") if existing else True)
                )
                is_public = bool(
                    raw.get("is_public", existing.get("is_public") if existing else False)
                )

                if is_public:
                    raw = {**raw, "token": "", "write_token": ""}
                # 令牌三态：未给键 = 保留；给了空串 = 清除；非空 = 覆盖。
                if "token" in raw and raw.get("token") is not None:
                    token_value = str(raw.get("token") or "")
                    if token_value:
                        self._credentials.set(f"source-{source_id}", token_value)
                        read_ref = f"source-{source_id}"
                    else:
                        self._credentials.delete(f"source-{source_id}")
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
                        self._credentials.set(f"source-{source_id}-write", write_value)
                        write_ref = f"source-{source_id}-write"
                        has_write = 1
                    else:
                        self._credentials.delete(f"source-{source_id}-write")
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
                    self._credentials.delete(ref)

        active_ids = [row["id"] for row in rows if row.get("enabled")]
        self._repo.pause_transfers_for_invalid_sources(active_ids)
        return self.settings()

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
        readable_ids = [str(row["id"]) for row in self._repo.list_sources() if self._readable(row)]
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
                )
            )
            if install_id:
                items[-1]["app_id"] = app_id
        sources_summary = []
        for row in self._repo.list_sources():
            if not self._readable(row):
                continue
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
            if include_secrets and not row.get("is_public"):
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
                }
                new_public = {
                    "name": item["name"],
                    "url": item["url"],
                    "protocol": item["protocol"],
                    "enabled": bool(item["enabled"]),
                    "is_public": bool(item["is_public"]),
                }
                if old_public != new_public:
                    changed = True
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
            if sid not in existing_rows and not item.get("has_token") and not item.get("is_public")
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
        for item in parsed["sources"]:
            source_id = str(item["id"])
            incoming_ids.add(source_id)
            existing = existing_rows.get(source_id)
            if item.get("has_token"):
                token_value = str(item.get("token") or "")
                if token_value:
                    self._credentials.set(f"source-{source_id}", token_value)
                    read_ref = f"source-{source_id}"
                else:
                    self._credentials.delete(f"source-{source_id}")
                    read_ref = ""
            elif existing:
                read_ref = str(existing.get("read_token_ref") or "")
                if not read_ref and self._credentials.get(f"source-{source_id}"):
                    read_ref = f"source-{source_id}"
            else:
                read_ref = ""

            if item.get("has_write_token"):
                write_value = str(item.get("write_token") or "")
                if write_value:
                    self._credentials.set(f"source-{source_id}-write", write_value)
                    write_ref = f"source-{source_id}-write"
                    has_write = 1
                else:
                    self._credentials.delete(f"source-{source_id}-write")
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
                    "protocol": str(item["protocol"]),
                    "is_public": bool(item["is_public"]),
                    "read_token_ref": read_ref,
                    "write_token_ref": write_ref,
                    "has_write": has_write,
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
                    self._credentials.delete(ref)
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
        if extra.get("manual") and actual_url and actual_url != extra.get("download_url"):
            raise AppError(CODE_BAD_REQUEST, "手动条目只能下载已登记的 ZIP 地址", field="url")
        if not actual_url:
            actual_url = str(extra.get("download_url") or "").strip()
        if not actual_url:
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
            "size_bytes": int(extra.get("size_bytes") or 0),
            "name": str(row.get("name") or app_key),
            "source_url": str(source.get("url") or ""),
        }


__all__ = ["RepositoryService", "CONFIG_BACKUP_REF", "DEFAULT_TOKEN_REF"]
