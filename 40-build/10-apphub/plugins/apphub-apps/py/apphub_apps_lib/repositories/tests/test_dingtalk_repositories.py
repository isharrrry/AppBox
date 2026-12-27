"""钉盘仓库源：添加、刷新、下载解析、配置导入导出与授权引用保护。"""

from __future__ import annotations

import json

import pytest

from apphub.application.shared.errors import (
    CODE_BAD_REQUEST,
    CODE_CONFIG_INVALID,
    CODE_NOT_FOUND,
    CODE_REPO_AUTH,
    AppError,
)
from apphub_apps_lib.outbound.app_paths import AppPaths
from apphub_apps_lib.outbound.credentials import Credentials
from apphub_apps_lib.outbound.sqlite_catalog.store import SqliteStore
from apphub_apps_lib.repositories.usecase import RepositoryService


class FakeDingTalk:
    def __init__(self) -> None:
        self.accounts = {
            "dd-1": {
                "id": "dd-1",
                "corp_id": "corp-1",
                "corp_name": "测试公司",
                "user_id": "u-1",
                "user_name": "张三",
                "client_id": "cid",
                "status": "active",
                "last_error": "",
                "last_checked_at": 1.0,
                "created_at": 1.0,
                "updated_at": 1.0,
            }
        }
        self.spaces = [
            {
                "space_id": "s1",
                "space_name": "示例软件空间",
                "space_type": "orgSpace",
                "root_folder_id": "root-1",
                "readable": True,
                "error": "",
            },
            {
                "space_id": "s2",
                "space_name": "无权限空间",
                "space_type": "orgSpace",
                "root_folder_id": "root-2",
                "readable": False,
                "error": "您没有权限访问该文件",
            },
            {
                "space_id": "ws-1",
                "space_name": "示例知识库",
                "space_type": "orgWikiSpace",
                "root_folder_id": "",
                "readable": True,
                "error": "",
            },
        ]
        self.folders = {
            "root-1": [
                {"fileId": "root-1", "name": "示例软件空间", "type": "FOLDER", "spaceId": "s1"},
                {"fileId": "sub-1", "name": "示例应用目录", "type": "FOLDER", "spaceId": "s1"},
                {"fileId": "sub-bad", "name": "其他空间目录", "type": "FOLDER", "spaceId": "s2"},
                {"fileId": "not-folder", "name": "说明.txt", "type": "FILE", "spaceId": "s1"},
            ]
        }
        # 知识库检查节点：故意用小写 nodeType + workspaceId + nodeId，覆盖 inspect 兼容逻辑。
        self.wiki_nodes = {
            "wiki-sub": {
                "nodeId": "wiki-sub",
                "name": "项目管理",
                "nodeType": "folder",
                "workspaceId": "ws-1",
            },
            "wiki-sub-2": {
                "nodeId": "wiki-sub-2",
                "name": "规范文档",
                "nodeType": "folder",
                "workspaceId": "ws-1",
            },
            "wiki-file": {
                "nodeId": "wiki-file",
                "name": "说明文档",
                "nodeType": "file",
                "workspaceId": "ws-1",
            },
        }
        self.collect_calls: list[dict] = []
        self.folder_calls: list[dict] = []
        self.items_by_folder = {
            "root-1": [
                {
                    "app_key": "DemoApp",
                    "version": "1.2.3",
                    "name": "DemoApp",
                    "category": "主控软件",
                    "description": "钉盘应用包：示例应用目录/DemoApp_1.2.3.zip",
                    "init_file": "DemoApp.exe",
                    "item_type": 3,
                    "size_text": "12.3 MB",
                    "icon": "",
                    "digest": "",
                    "extra": {
                        "download_node_id": "zip-node-1",
                        "zip_name": "DemoApp_1.2.3.zip",
                        "zip_size_bytes": 1048576,
                        "rel_path": "示例应用目录/DemoApp_1.2.3.zip",
                        "yml_name": "",
                        "yml_node_id": "",
                        "entry_hint": "DemoApp.exe",
                        "source_kind": "filename",
                        "plugin_hint": False,
                        "unverified": True,
                    },
                }
            ],
            "sub-1": [
                {
                    "app_key": "SubApp",
                    "version": "1.0.0",
                    "name": "SubApp",
                    "category": "",
                    "description": "子目录包",
                    "init_file": "SubApp.exe",
                    "item_type": 3,
                    "size_text": "1.0 MB",
                    "icon": "",
                    "digest": "",
                    "extra": {
                        "download_node_id": "zip-sub",
                        "zip_name": "SubApp_1.0.0.zip",
                        "zip_size_bytes": 1048576,
                        "rel_path": "示例子目录/SubApp_1.0.0.zip",
                        "yml_name": "",
                        "source_kind": "filename",
                    },
                }
            ],
        }
        self.wiki_items_by_folder: dict[str, list[dict]] = {
            "ws-1:": [
                {
                    "app_key": "WikiApp",
                    "version": "2.0.0",
                    "name": "WikiApp",
                    "category": "知识库应用",
                    "description": "知识库应用包：WikiApp_2.0.0.zip",
                    "init_file": "WikiApp.exe",
                    "item_type": 3,
                    "size_text": "2.0 MB",
                    "icon": "",
                    "digest": "",
                    "extra": {
                        "download_node_id": "wiki-zip-node",
                        "zip_name": "WikiApp_2.0.0.zip",
                        "zip_size_bytes": 2097152,
                        "rel_path": "WikiApp_2.0.0.zip",
                        "yml_name": "",
                        "yml_node_id": "",
                        "entry_hint": "WikiApp.exe",
                        "source_kind": "filename",
                        "plugin_hint": False,
                        "unverified": True,
                    },
                }
            ]
        }
        self.deleted: list[str] = []
        self.warnings: list[str] = []
        self.truncated = False

    def settings(self) -> dict:
        return {
            "dws_path": "",
            "dws_available": True,
            "dws_resolved_path": "fake-dws",
            "dws_error": "",
        }

    def update_settings(self, payload: dict) -> dict:
        return self.settings()

    def list_accounts(self, check: bool = True) -> list[dict]:
        return [dict(item) for item in self.accounts.values()]

    def get_account_meta(self, account_id: str) -> dict:
        if account_id not in self.accounts:
            raise AppError(CODE_NOT_FOUND, f"钉钉授权不存在：{account_id}", field="account_id")
        return dict(self.accounts[account_id])

    def delete_account(self, account_id: str) -> dict:
        self.deleted.append(account_id)
        self.accounts.pop(account_id, None)
        return {"deleted": True, "id": account_id}

    def start_login(self, *, target_account_id: str = "") -> dict:
        return {"session_id": "sess-1", "status": "pending", "auth_url": "https://login.dingtalk.com/oauth2/auth?x=1", "error": "", "account_id": ""}

    def login_status(self, session_id: str) -> dict:
        return {"session_id": session_id, "status": "pending", "auth_url": "", "error": "", "account_id": ""}

    def cancel_login(self, session_id: str) -> dict:
        return {"session_id": session_id, "status": "canceled", "auth_url": "", "error": "", "account_id": ""}

    def list_spaces(self, account_id: str) -> dict:
        self.get_account_meta(account_id)
        return {"account_id": account_id, "spaces": [dict(space) for space in self.spaces], "warnings": []}

    def list_folders(
        self,
        account_id: str,
        folder_id: str,
        *,
        space_id: str = "",
        space_type: str = "",
    ) -> dict:
        self.folder_calls.append(
            {
                "account_id": account_id,
                "folder_id": folder_id,
                "space_id": space_id,
                "space_type": space_type,
            }
        )
        return {
            "account_id": account_id,
            "folder_id": folder_id,
            "space_id": space_id,
            "space_type": space_type,
            "folders": [],
            "truncated": False,
        }

    def inspect_node(self, account_id: str, node_id: str) -> dict:
        if node_id in self.wiki_nodes:
            return dict(self.wiki_nodes[node_id])
        for nodes in self.folders.values():
            for node in nodes:
                if node["fileId"] == node_id:
                    return dict(node)
        raise AppError(CODE_NOT_FOUND, f"节点不存在：{node_id}", field="folder_id")

    def collect_source_items(
        self,
        account_id: str,
        start_folder_id: str,
        *,
        depth: int = 3,
        space_type: str = "",
        space_id: str = "",
    ) -> dict:
        self.collect_calls.append(
            {
                "account_id": account_id,
                "folder_id": start_folder_id,
                "depth": depth,
                "space_type": space_type,
                "space_id": space_id,
            }
        )
        if space_type in ("myWikiSpace", "orgWikiSpace"):
            items = self.wiki_items_by_folder.get(f"{space_id}:{start_folder_id}", [])
        else:
            items = self.items_by_folder.get(start_folder_id, [])
        return {
            "items": [dict(item) for item in items],
            "warnings": list(self.warnings),
            "truncated": bool(self.truncated),
        }

    def download_url(self, account_id: str, node_id: str) -> dict:
        return {
            "url": f"https://download.example.invalid/{node_id}?sign=1",
            "headers": {},
            "file_name": f"{node_id}.zip",
            "file_size": 1048576,
        }


def _service(tmp_path, fake: FakeDingTalk | None = None):
    store = SqliteStore(tmp_path / "apphub.sqlite3")
    paths = AppPaths(tmp_path / "data")
    credentials = Credentials(tmp_path / "config" / "credentials.json")
    fake = fake or FakeDingTalk()
    service = RepositoryService(store, credentials, paths, dingtalk=fake)
    return store, service, fake, paths


def test_dingtalk_source_unlocks_repository_and_refreshes_catalog(tmp_path):
    store, service, fake, _ = _service(tmp_path)
    try:
        assert service.is_unlocked() is False
        added = service.dingtalk_add_sources(
            "dd-1",
            {
                "items": [
                    {
                        "space_id": "s1",
                        "folder_id": "root-1",
                        "scan_depth": 2,
                    }
                ]
            },
        )
        assert len(added["added"]) == 1
        source = added["added"][0]
        assert source["protocol"] == "dingtalk"
        assert source["auth_id"] == "dd-1"
        assert source["space_id"] == "s1"
        assert source["root_folder_id"] == "root-1"
        assert source["folder_id"] == "root-1"
        assert source["scan_depth"] == 2
        assert service.is_unlocked() is True

        refreshed = service.refresh(source["id"])
        assert refreshed["refreshed"][0]["ok"] is True
        assert refreshed["refreshed"][0]["count"] == 1
        assert refreshed["refreshed"][0]["warnings"] == []
        assert fake.collect_calls == [
            {
                "account_id": "dd-1",
                "folder_id": "root-1",
                "depth": 2,
                "space_type": "orgSpace",
                "space_id": "s1",
            }
        ]
        catalog = service.list_catalog()
        assert catalog["total"] == 1
        item = catalog["items"][0]
        assert item["app_key"] == "DemoApp"
        assert item["version"] == "1.2.3"
        assert item["init_file"] == "DemoApp.exe"
        assert item["rel_path"] == "示例应用目录/DemoApp_1.2.3.zip"
        assert item["protocol"] == "dingtalk"
        assert item["space_name"] == "示例软件空间"
        assert item["folder_path"] == "示例应用目录"
        assert item["zip_name"] == "DemoApp_1.2.3.zip"
        assert item["full_path"] == "示例软件空间/示例应用目录/DemoApp_1.2.3.zip"
        assert item["yml_name"] == ""
        assert item["source_kind"] == "filename"
    finally:
        store.close()


def test_dingtalk_add_sources_rejects_unreadable_space_and_verifies_folder(tmp_path):
    store, service, _fake, _ = _service(tmp_path)
    try:
        with pytest.raises(AppError) as info:
            service.dingtalk_add_sources("dd-1", {"items": [{"space_id": "s2"}]})
        assert info.value.code == CODE_REPO_AUTH

        with pytest.raises(AppError) as info:
            service.dingtalk_add_sources(
                "dd-1", {"items": [{"space_id": "s1", "folder_id": "sub-bad"}]}
            )
        assert info.value.code == CODE_BAD_REQUEST
        assert "不属于" in info.value.message

        with pytest.raises(AppError) as info:
            service.dingtalk_add_sources(
                "dd-1", {"items": [{"space_id": "s1", "folder_id": "not-folder"}]}
            )
        assert "不是文件夹" in info.value.message
    finally:
        store.close()


def test_dingtalk_add_sources_subfolder_and_duplicate_detection(tmp_path):
    store, service, _fake, _ = _service(tmp_path)
    try:
        first = service.dingtalk_add_sources(
            "dd-1",
            {"items": [{"space_id": "s1", "folder_id": "sub-1", "folder_path": "示例应用目录"}]},
        )
        source = first["added"][0]
        assert source["folder_id"] == "sub-1"
        assert source["folder_path"] == "示例应用目录"
        assert source["name"] == "示例软件空间/示例应用目录"
        # 再加一次同空间同目录：返回 duplicates，不重复建源。
        again = service.dingtalk_add_sources(
            "dd-1", {"items": [{"space_id": "s1", "folder_id": "sub-1"}]}
        )
        assert again["added"] == []
        assert again["duplicates"] == [source["id"]]
        refresh = service.refresh(source["id"])
        assert refresh["refreshed"][0]["count"] == 1
        item = service.list_catalog()["items"][0]
        assert item["app_key"] == "SubApp"
        assert item["space_name"] == "示例软件空间"
        assert item["folder_path"] == "示例应用目录/示例子目录"
        assert item["zip_name"] == "SubApp_1.0.0.zip"
        assert item["full_path"] == "示例软件空间/示例应用目录/示例子目录/SubApp_1.0.0.zip"
    finally:
        store.close()


def test_dingtalk_new_subfolder_source_requires_complete_folder_path(tmp_path):
    store, service, _fake, _ = _service(tmp_path)
    try:
        with pytest.raises(AppError) as info:
            service.dingtalk_add_sources(
                "dd-1", {"items": [{"space_id": "s1", "folder_id": "sub-1"}]}
            )
        assert info.value.code == CODE_BAD_REQUEST
        assert "folder_path" in info.value.message

        # 已存在的源再次提交时不带 folder_path 仍应识别为重复，而不是报新增校验错误。
        first = service.dingtalk_add_sources(
            "dd-1",
            {"items": [{"space_id": "s1", "folder_id": "sub-1", "folder_path": "示例应用目录"}]},
        )
        again = service.dingtalk_add_sources(
            "dd-1", {"items": [{"space_id": "s1", "folder_id": "sub-1"}]}
        )
        assert again["added"] == []
        assert again["duplicates"] == [first["added"][0]["id"]]
    finally:
        store.close()


def test_dingtalk_catalog_exposes_appitem_sidecar_metadata(tmp_path):
    store, service, fake, _ = _service(tmp_path)
    try:
        added = service.dingtalk_add_sources("dd-1", {"items": [{"space_id": "s1"}]})
        source_id = added["added"][0]["id"]
        fake.items_by_folder["root-1"][0]["extra"].update(
            {
                "yml_name": "DemoApp_1.2.3.yml",
                "yml_node_id": "yml-node-1",
                "source_kind": "appitem",
            }
        )
        service.refresh(source_id)
        item = service.list_catalog()["items"][0]
        assert item["space_name"] == "示例软件空间"
        assert item["folder_path"] == "示例应用目录"
        assert item["zip_name"] == "DemoApp_1.2.3.zip"
        assert item["full_path"] == "示例软件空间/示例应用目录/DemoApp_1.2.3.zip"
        assert item["yml_name"] == "DemoApp_1.2.3.yml"
        assert item["source_kind"] == "appitem"
    finally:
        store.close()


def test_dingtalk_add_sources_batch_is_atomic(tmp_path):
    store, service, _fake, _ = _service(tmp_path)
    try:
        with pytest.raises(AppError) as info:
            service.dingtalk_add_sources(
                "dd-1",
                {
                    "items": [
                        {"space_id": "s1", "folder_id": "root-1"},
                        {"space_id": "s1", "folder_id": "not-folder"},
                    ]
                },
            )
        assert info.value.code == CODE_BAD_REQUEST
        # 第一项校验通过但第二项失败：不能留下半份仓库源。
        assert service.settings()["sources"] == []
        assert service.is_unlocked() is False
    finally:
        store.close()


def test_dingtalk_resolve_download_uses_node_id_and_rejects_custom_url(tmp_path):
    store, service, _fake, _ = _service(tmp_path)
    try:
        added = service.dingtalk_add_sources("dd-1", {"items": [{"space_id": "s1"}]})
        source_id = added["added"][0]["id"]
        service.refresh(source_id)
        resolved = service.resolve_download(source_id, "DemoApp", "1.2.3")
        assert resolved["url"].startswith("https://download.example.invalid/zip-node-1")
        assert resolved["init_file"] == "DemoApp.exe"
        assert resolved["size_bytes"] == 1048576
        assert resolved["item_type"] == 3
        assert service.source_auth_token(source_id) == ""

        with pytest.raises(AppError) as info:
            service.resolve_download(
                source_id, "DemoApp", "1.2.3", url="https://evil.invalid/x.zip"
            )
        assert info.value.code == CODE_BAD_REQUEST

        with pytest.raises(AppError) as info:
            service.add_manual_item(
                {
                    "source_id": source_id,
                    "app_key": "X",
                    "version": "1.0",
                    "name": "X",
                    "download_url": "https://x.invalid/x.zip",
                }
            )
        assert info.value.code == CODE_BAD_REQUEST
        assert "钉盘源" in info.value.message
    finally:
        store.close()


def test_dingtalk_depth_change_clears_cached_catalog(tmp_path):
    store, service, _fake, _ = _service(tmp_path)
    try:
        added = service.dingtalk_add_sources("dd-1", {"items": [{"space_id": "s1"}]})
        source_id = added["added"][0]["id"]
        service.refresh(source_id)
        assert service.list_catalog()["total"] == 1
        # 通过设置接口把扫描深度改为 1（同时保留其他字段）。
        settings = service.settings()
        rows = []
        for row in settings["sources"]:
            if row["id"] == source_id:
                rows.append({**row, "scan_depth": 1})
        updated = service.update_settings({"sources": rows})
        assert updated["sources"][0]["scan_depth"] == 1
        assert service.list_catalog()["total"] == 0
    finally:
        store.close()


def test_dingtalk_accounts_view_and_delete_reference_guard(tmp_path):
    store, service, fake, _ = _service(tmp_path)
    try:
        overview = service.dingtalk_accounts()
        assert overview["accounts"][0]["display_name"] == "张三"
        assert overview["accounts"][0]["source_count"] == 0
        added = service.dingtalk_add_sources("dd-1", {"items": [{"space_id": "s1"}]})
        source_id = added["added"][0]["id"]
        overview = service.dingtalk_accounts()
        assert overview["accounts"][0]["source_count"] == 1
        with pytest.raises(AppError) as info:
            service.delete_dingtalk_account("dd-1")
        assert info.value.code == CODE_BAD_REQUEST
        assert source_id in info.value.message
        assert fake.deleted == []

        settings = service.settings()
        remaining = [
            {key: value for key, value in row.items() if key in (
                "id", "name", "url", "protocol", "enabled", "is_public",
                "auth_id", "space_id", "space_name", "root_folder_id",
                "folder_id", "folder_path", "scan_depth",
            )}
            for row in settings["sources"]
            if row["id"] != source_id
        ]
        service.update_settings({"sources": remaining})
        deleted = service.delete_dingtalk_account("dd-1")
        assert deleted["deleted"] is True
        assert fake.deleted == ["dd-1"]
    finally:
        store.close()


def test_dingtalk_spaces_marks_existing_sources_and_login_helpers(tmp_path):
    store, service, _fake, _ = _service(tmp_path)
    try:
        spaces = service.dingtalk_spaces("dd-1")
        s1 = next(item for item in spaces["spaces"] if item["space_id"] == "s1")
        assert s1["readable"] is True
        assert s1["source_count"] == 0
        service.dingtalk_add_sources("dd-1", {"items": [{"space_id": "s1"}]})
        spaces = service.dingtalk_spaces("dd-1")
        s1 = next(item for item in spaces["spaces"] if item["space_id"] == "s1")
        assert s1["source_count"] == 1
        assert s1["root_source_id"]
        assert service.dingtalk_folders("dd-1", "root-1")["folder_id"] == "root-1"
        started = service.start_dingtalk_login()
        assert started["session_id"] == "sess-1"
        assert service.dingtalk_login_status("sess-1")["status"] == "pending"
        assert service.cancel_dingtalk_login("sess-1")["status"] == "canceled"
    finally:
        store.close()


def test_dingtalk_source_export_import_roundtrip_and_missing_auth_warning(tmp_path):
    store, service, fake, _ = _service(tmp_path)
    try:
        service.dingtalk_add_sources(
            "dd-1",
            {"items": [{"space_id": "s1", "folder_id": "sub-1", "folder_path": "子目录", "scan_depth": 4}]},
        )
        exported = service.export_config(include_secrets=True)["text"]
        payload = json.loads(exported)
        source = payload["sources"][0]
        assert source["protocol"] == "dingtalk"
        assert source["auth_id"] == "dd-1"
        assert source["space_id"] == "s1"
        assert source["folder_id"] == "sub-1"
        assert source["scan_depth"] == 4
        assert "token" not in source

        preview = service.preview_config(exported)
        assert preview["added"] == [] and preview["removed"] == []
        assert preview["warnings"] == []

        # 换一台没有该授权的机器预览：不应误报品牌警告，而应提示授权不存在。
        fake.accounts.pop("dd-1")
        missing_preview = service.preview_config(exported)
        assert any("钉钉授权" in note and "不存在" in note for note in missing_preview["warnings"])
    finally:
        store.close()


def test_dingtalk_update_settings_validates_fields(tmp_path):
    store, service, _fake, _ = _service(tmp_path)
    try:
        with pytest.raises(AppError) as info:
            service.update_settings(
                {"sources": [{"name": "缺授权", "protocol": "dingtalk", "space_id": "s1"}]}
            )
        assert info.value.code == CODE_BAD_REQUEST

        with pytest.raises(AppError) as info:
            service.update_settings(
                {
                    "sources": [
                        {
                            "name": "坏深度",
                            "protocol": "dingtalk",
                            "auth_id": "dd-1",
                            "space_id": "s1",
                            "root_folder_id": "root-1",
                            "folder_id": "root-1",
                            "scan_depth": 9,
                        }
                    ]
                }
            )
        assert info.value.code == CODE_BAD_REQUEST
        assert "1..5" in info.value.message

        with pytest.raises(AppError) as info:
            service.update_settings(
                {
                    "sources": [
                        {
                            "name": "授权不存在",
                            "protocol": "dingtalk",
                            "auth_id": "dd-missing",
                            "space_id": "s1",
                            "root_folder_id": "root-1",
                        }
                    ]
                }
            )
        assert info.value.code == CODE_NOT_FOUND
    finally:
        store.close()


def test_missing_dingtalk_integration_raises_clear_error(tmp_path):
    store = SqliteStore(tmp_path / "apphub.sqlite3")
    paths = AppPaths(tmp_path / "data")
    credentials = Credentials(tmp_path / "config" / "credentials.json")
    service = RepositoryService(store, credentials, paths)
    try:
        with pytest.raises(AppError) as info:
            service.dingtalk_accounts()
        assert info.value.code == CODE_CONFIG_INVALID
    finally:
        store.close()


def test_dingtalk_truncated_refresh_keeps_old_catalog_and_marks_error(tmp_path):
    store, service, fake, _ = _service(tmp_path)
    try:
        added = service.dingtalk_add_sources("dd-1", {"items": [{"space_id": "s1"}]})
        source_id = added["added"][0]["id"]
        first = service.refresh(source_id)
        assert first["refreshed"][0]["ok"] is True
        assert service.list_catalog()["total"] == 1

        fake.truncated = True
        second = service.refresh(source_id)
        row = second["refreshed"][0]
        assert row["ok"] is False
        assert "未完整" in row["error"]
        # 旧目录缓存与成功态保留，不被不完整扫描清空。
        assert service.list_catalog()["total"] == 1
        source = service.get_source_raw(source_id)
        assert "未完整" in str(source.get("last_error") or "")
    finally:
        store.close()


def test_update_settings_failure_keeps_old_credentials(tmp_path):
    store, service, _fake, _ = _service(tmp_path)
    try:
        service.update_settings(
            {
                "sources": [
                    {
                        "id": "src-a",
                        "name": "旧源",
                        "url": "http://127.0.0.1:5090",
                        "protocol": "appbox",
                        "token": "keep-me",
                    }
                ]
            }
        )
        assert service.get_source_raw("src-a")["protocol"] == "appbox"
        original_token = service._source_token(service.get_source_raw("src-a"))
        assert original_token == "keep-me"

        # 第一行把旧源改成 dingtalk（会清理旧令牌），第二行缺 auth_id 应导致整体校验失败。
        with pytest.raises(AppError) as info:
            service.update_settings(
                {
                    "sources": [
                        {
                            "id": "src-a",
                            "name": "改钉盘",
                            "protocol": "dingtalk",
                            "auth_id": "dd-1",
                            "space_id": "s1",
                            "root_folder_id": "root-1",
                            "folder_id": "root-1",
                        },
                        {
                            "id": "src-b",
                            "name": "坏源",
                            "protocol": "dingtalk",
                            "space_id": "s1",
                        },
                    ]
                }
            )
        assert info.value.code == CODE_BAD_REQUEST
        raw = service.get_source_raw("src-a")
        assert raw["protocol"] == "appbox"
        assert service._source_token(raw) == "keep-me"
    finally:
        store.close()


def test_config_import_requires_dingtalk_folder_id(tmp_path):
    store, service, _fake, _ = _service(tmp_path)
    try:
        text = json.dumps(
            {
                "format": "apphub-config-v1",
                "sources": [
                    {
                        "id": "dd-src",
                        "name": "缺目录",
                        "protocol": "dingtalk",
                        "auth_id": "dd-1",
                        "space_id": "s1",
                    }
                ],
            },
            ensure_ascii=False,
        )
        with pytest.raises(AppError) as info:
            service.preview_config(text)
        assert info.value.code == CODE_CONFIG_INVALID
    finally:
        store.close()


def test_dingtalk_add_sources_rejects_inspect_without_folder_type(tmp_path):
    store, service, fake, _ = _service(tmp_path)
    try:
        fake.folders["root-1"].append({"fileId": "unknown-type", "name": "未知节点"})
        with pytest.raises(AppError) as info:
            service.dingtalk_add_sources(
                "dd-1",
                {"items": [{"space_id": "s1", "folder_id": "unknown-type"}]},
            )
        assert info.value.code == CODE_BAD_REQUEST
        assert "不是文件夹" in info.value.message
    finally:
        store.close()


def test_dingtalk_add_wiki_root_source_without_root_folder_id(tmp_path):
    store, service, fake, _ = _service(tmp_path)
    try:
        added = service.dingtalk_add_sources(
            "dd-1", {"items": [{"space_id": "ws-1", "scan_depth": 2}]}
        )
        assert len(added["added"]) == 1
        source = added["added"][0]
        assert source["space_id"] == "ws-1"
        assert source["space_type"] == "orgWikiSpace"
        assert source["space_name"] == "示例知识库"
        assert source["root_folder_id"] == ""
        assert source["folder_id"] == ""
        assert source["folder_path"] == ""
        assert source["url"] == "dingtalk://ws-1/"
        assert service.is_unlocked() is True

        refreshed = service.refresh(source["id"])
        assert refreshed["refreshed"][0]["ok"] is True
        assert refreshed["refreshed"][0]["count"] == 1
        assert fake.collect_calls[-1] == {
            "account_id": "dd-1",
            "folder_id": "",
            "depth": 2,
            "space_type": "orgWikiSpace",
            "space_id": "ws-1",
        }
        item = service.list_catalog()["items"][0]
        assert item["app_key"] == "WikiApp"
        assert item["space_name"] == "示例知识库"
        assert item["full_path"] == "示例知识库/WikiApp_2.0.0.zip"

        spaces = service.dingtalk_spaces("dd-1")
        wiki_space = next(
            space for space in spaces["spaces"] if space["space_id"] == "ws-1"
        )
        assert wiki_space["space_type"] == "orgWikiSpace"
        assert wiki_space["source_count"] == 1
        assert wiki_space["root_source_id"] == source["id"]
    finally:
        store.close()


def test_dingtalk_add_wiki_subfolder_accepts_lowercase_inspect_fields(tmp_path):
    store, service, fake, _ = _service(tmp_path)
    try:
        added = service.dingtalk_add_sources(
            "dd-1",
            {
                "items": [
                    {
                        "space_id": "ws-1",
                        "folder_id": "wiki-sub",
                        "folder_path": "项目管理/规范",
                        "folder_name": "规范",
                    }
                ]
            },
        )
        source = added["added"][0]
        assert source["space_type"] == "orgWikiSpace"
        assert source["root_folder_id"] == ""
        assert source["folder_id"] == "wiki-sub"
        assert source["folder_path"] == "项目管理/规范"
        assert source["name"] == "示例知识库/项目管理/规范"

        # 同一知识库节点的重复添加返回 duplicates，而不是报缺 folder_path。
        again = service.dingtalk_add_sources(
            "dd-1", {"items": [{"space_id": "ws-1", "folder_id": "wiki-sub"}]}
        )
        assert again["added"] == []
        assert again["duplicates"] == [source["id"]]

        # 知识库子目录没给 folder_path 时，用 inspect 返回的名称兜底（不强制失败）。
        second = service.dingtalk_add_sources(
            "dd-1", {"items": [{"space_id": "ws-1", "folder_id": "wiki-sub-2"}]}
        )
        assert second["added"][0]["folder_path"] == "规范文档"

        # 文件节点不能当目录加入。
        with pytest.raises(AppError) as info:
            service.dingtalk_add_sources(
                "dd-1", {"items": [{"space_id": "ws-1", "folder_id": "wiki-file"}]}
            )
        assert info.value.code == CODE_BAD_REQUEST
        assert "不是文件夹" in info.value.message
    finally:
        store.close()


def test_dingtalk_add_wiki_subfolder_accepts_drive_inspect_space_id(tmp_path):
    """真实 drive +inspect 对知识库节点返回钉盘数字 spaceId，不能用它比较 workspaceId。"""
    store, service, fake, _ = _service(tmp_path)
    try:
        fake.wiki_nodes["wiki-edge"] = {
            "nodeId": "wiki-edge",
            "name": "3000000003",
            "nodeType": "folder",
            "spaceId": "3000000004",
        }
        added = service.dingtalk_add_sources(
            "dd-1",
            {
                "items": [
                    {
                        "space_id": "ws-1",
                        "folder_id": "wiki-edge",
                        "folder_path": "归档/示例项目",
                        "folder_name": "示例项目",
                    }
                ]
            },
        )
        source = added["added"][0]
        assert source["space_type"] == "orgWikiSpace"
        assert source["space_id"] == "ws-1"
        assert source["folder_id"] == "wiki-edge"
        assert source["folder_path"] == "归档/示例项目"
        assert source["name"] == "示例知识库/归档/示例项目"
        # 归属验证走 wiki node list，而不是拿 drive inspect 的钉盘 spaceId 比较。
        assert any(
            call["folder_id"] == "wiki-edge"
            and call["space_id"] == "ws-1"
            and call["space_type"] == "orgWikiSpace"
            for call in fake.folder_calls
        )
    finally:
        store.close()


def test_dingtalk_folders_forwards_space_context(tmp_path):
    store, service, fake, _ = _service(tmp_path)
    try:
        result = service.dingtalk_folders(
            "dd-1", "", space_id="ws-1", space_type="orgWikiSpace"
        )
        assert result["space_id"] == "ws-1"
        assert result["space_type"] == "orgWikiSpace"
        assert fake.folder_calls == [
            {
                "account_id": "dd-1",
                "folder_id": "",
                "space_id": "ws-1",
                "space_type": "orgWikiSpace",
            }
        ]
    finally:
        store.close()


def test_dingtalk_wiki_config_export_import_preserves_space_type(tmp_path):
    store, service, fake, _ = _service(tmp_path)
    try:
        service.dingtalk_add_sources(
            "dd-1",
            {
                "items": [
                    {"space_id": "ws-1", "scan_depth": 4},
                    {
                        "space_id": "ws-1",
                        "folder_id": "wiki-sub",
                        "folder_path": "项目管理",
                    },
                ]
            },
        )
        exported = service.export_config(include_secrets=True)["text"]
        payload = json.loads(exported)
        root_source = next(item for item in payload["sources"] if item["folder_id"] == "")
        assert root_source["space_type"] == "orgWikiSpace"
        assert root_source["space_id"] == "ws-1"
        assert root_source["root_folder_id"] == ""
        assert root_source["folder_id"] == ""

        preview = service.preview_config(exported)
        assert preview["added"] == [] and preview["removed"] == []
        assert preview["warnings"] == []

        # 导入后仍能识别知识库空间类型并保持可读。
        service.update_settings({"sources": []})
        imported = service.import_config(exported, confirm=True)
        assert imported["unlocked"] is True
        imported_root = next(
            row for row in imported["sources"] if row["folder_id"] == ""
        )
        assert imported_root["space_type"] == "orgWikiSpace"

        # 未知空间类型应在解析配置阶段被拒绝。
        bad = json.dumps(
            {
                "format": "apphub-config-v1",
                "sources": [
                    {
                        "id": "bad-wiki",
                        "name": "坏知识库源",
                        "protocol": "dingtalk",
                        "auth_id": "dd-1",
                        "space_id": "ws-1",
                        "space_type": "wikiSpace",
                    }
                ],
            },
            ensure_ascii=False,
        )
        with pytest.raises(AppError) as info:
            service.preview_config(bad)
        assert info.value.code == CODE_CONFIG_INVALID
    finally:
        store.close()


def test_dingtalk_update_settings_accepts_wiki_root_without_folder(tmp_path):
    store, service, _fake, _ = _service(tmp_path)
    try:
        updated = service.update_settings(
            {
                "sources": [
                    {
                        "id": "wiki-src",
                        "name": "知识库根",
                        "protocol": "dingtalk",
                        "auth_id": "dd-1",
                        "space_id": "ws-1",
                        "space_type": "myWikiSpace",
                        "root_folder_id": "",
                        "folder_id": "",
                        "folder_path": "",
                        "scan_depth": 3,
                    }
                ]
            }
        )
        assert updated["unlocked"] is True
        source = updated["sources"][0]
        assert source["space_type"] == "myWikiSpace"
        assert source["root_folder_id"] == ""
        assert source["folder_id"] == ""
    finally:
        store.close()
