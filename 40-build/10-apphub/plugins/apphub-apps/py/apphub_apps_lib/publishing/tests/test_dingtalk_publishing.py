"""推送到钉盘仓库源：生成/更新同名 AppItem yml、重名保护与失败回滚。"""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pytest

from apphub.application.shared.errors import CODE_PUBLISH_FAILED, AppError
from apphub_apps_lib.dingtalk.appitem import parse_appitem_raw
from apphub_apps_lib.outbound import package_io
from apphub_apps_lib.outbound.app_paths import AppPaths
from apphub_apps_lib.outbound.credentials import Credentials
from apphub_apps_lib.outbound.sqlite_catalog.store import SqliteStore
from apphub_apps_lib.publishing.usecase import PublishingService


class FakeDingTalk:
    def __init__(self, entries: list[dict] | None = None) -> None:
        self.entries: list[dict] = [dict(item) for item in (entries or [])]
        self.yml_texts: dict[str, str] = {}
        self.upload_calls: list[dict] = []
        self.deleted: list[str] = []
        self.delete_calls: list[dict] = []
        self.list_folder_calls: list[dict] = []
        self.fail_on_upload_index: int | None = None
        self.truncated = False
        self._seq = 0
        for item in self.entries:
            if item.get("name", "").endswith((".yml", ".yaml")) and "text" in item:
                self.yml_texts[item["node_id"]] = item["text"]

    def list_folder(
        self,
        account_id: str,
        folder_id: str,
        *,
        space_id: str = "",
        space_type: str = "",
    ) -> dict:
        self.list_folder_calls.append(
            {
                "account_id": account_id,
                "folder_id": folder_id,
                "space_id": space_id,
                "space_type": space_type,
            }
        )
        return {
            "files": [
                {"node_id": item["node_id"], "name": item["name"], "type": "FILE", "size": len(item.get("text", ""))}
                for item in self.entries
            ],
            "truncated": bool(self.truncated),
            "pages": 1,
        }

    def download_text(self, account_id: str, node_id: str, *, max_bytes: int = 512 * 1024) -> str:
        if node_id not in self.yml_texts:
            raise AppError(CODE_PUBLISH_FAILED, "模拟读取 yml 失败")
        return self.yml_texts[node_id]

    def upload_file(
        self,
        account_id: str,
        local_path: Path,
        *,
        folder_id: str = "",
        space_id: str = "",
        remote_name: str = "",
        overwrite_node_id: str = "",
        space_type: str = "",
    ) -> dict:
        index = len(self.upload_calls)
        call = {
            "account_id": account_id,
            "path": str(local_path),
            "bytes": Path(local_path).read_bytes(),
            "folder_id": folder_id,
            "space_id": space_id,
            "remote_name": remote_name,
            "overwrite_node_id": overwrite_node_id,
            "space_type": space_type,
        }
        self.upload_calls.append(call)
        if self.fail_on_upload_index is not None and index == self.fail_on_upload_index:
            raise AppError(CODE_PUBLISH_FAILED, "模拟上传失败")
        self._seq += 1
        node_id = overwrite_node_id or f"uploaded-{self._seq}"
        if overwrite_node_id:
            for item in self.entries:
                if item["node_id"] == overwrite_node_id:
                    item["name"] = remote_name or item["name"]
                    item["text"] = Path(local_path).read_text(encoding="utf-8", errors="replace")
                    break
        else:
            self.entries.append(
                {
                    "node_id": node_id,
                    "name": remote_name or Path(local_path).name,
                    "text": Path(local_path).read_text(encoding="utf-8", errors="replace")
                    if local_path.suffix.lower() in (".yml", ".yaml")
                    else "",
                }
            )
        return {"node_id": node_id, "name": remote_name, "size": Path(local_path).stat().st_size}

    def delete_node(
        self,
        account_id: str,
        node_id: str,
        *,
        space_id: str = "",
        space_type: str = "",
    ) -> dict:
        self.deleted.append(node_id)
        self.delete_calls.append(
            {
                "account_id": account_id,
                "node_id": node_id,
                "space_id": space_id,
                "space_type": space_type,
            }
        )
        self.entries = [item for item in self.entries if item["node_id"] != node_id]
        return {"ok": True}


def _setup(tmp_path: Path, fake: FakeDingTalk, *, source_overrides: dict | None = None):
    store = SqliteStore(tmp_path / "apphub.sqlite3")
    paths = AppPaths(tmp_path / "data")
    credentials = Credentials(tmp_path / "config" / "credentials.json")
    root = tmp_path / "installed"
    root.mkdir()
    (root / "DemoApp.exe").write_bytes(b"exe-bytes")
    (root / "README.txt").write_text("readme", encoding="utf-8")
    manifest = json.dumps(
        {
            "files": {
                "DemoApp.exe": package_io.sha256_file(root / "DemoApp.exe"),
                "README.txt": package_io.sha256_file(root / "README.txt"),
            }
        }
    )
    store.execute(
        "INSERT INTO apps (id, external_id, source_id, name, category, description, icon, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("app-demo", "DemoApp", "", "DemoApp 主控", "主控软件", "一体化仿真主控软件", "", 1.0, 1.0),
    )
    store.execute(
        "INSERT INTO installs (id, app_id, version, name, kind, install_path, entry, category, description, "
        "manifest_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "inst-rts",
            "app-demo",
            "1.2.3",
            "DemoApp 主控",
            "managed",
            str(root),
            "DemoApp.exe",
            "主控软件",
            "一体化仿真主控软件",
            manifest,
            1.0,
            1.0,
        ),
    )
    source = {
        "id": "src-dd",
        "name": "示例软件空间",
        "url": "dingtalk://s1/folder-1",
        "protocol": "dingtalk",
        "auth_id": "dd-1",
        "space_id": "s1",
        "space_type": "",
        "space_name": "示例软件空间",
        "root_folder_id": "root-1",
        "folder_id": "folder-1",
        "folder_path": "",
        "scan_depth": 3,
        "enabled": 1,
    }
    source.update(source_overrides or {})
    store.execute(
        "INSERT INTO sources (id, name, url, protocol, is_public, auth_id, space_id, space_type, space_name, "
        "root_folder_id, folder_id, folder_path, scan_depth, enabled, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1.0, 1.0)",
        (
            source["id"],
            source["name"],
            source["url"],
            source["protocol"],
            source["auth_id"],
            source["space_id"],
            source["space_type"],
            source["space_name"],
            source["root_folder_id"],
            source["folder_id"],
            source["folder_path"],
            source["scan_depth"],
            source["enabled"],
        ),
    )
    service = PublishingService(store, paths, credentials, dingtalk=fake)
    return service, store, root


def test_push_dingtalk_uploads_zip_and_generates_appitem_yml(tmp_path):
    fake = FakeDingTalk()
    service, _store, _root = _setup(tmp_path, fake)
    result = service.push("inst-rts", "src-dd")
    assert result["protocol"] == "dingtalk"
    assert len(fake.upload_calls) == 2
    zip_call, yml_call = fake.upload_calls
    assert zip_call["remote_name"] == "DemoApp_1.2.3.zip"
    assert zip_call["folder_id"] == "folder-1"
    assert zip_call["space_id"] == "s1"
    assert zip_call["overwrite_node_id"] == ""
    with zipfile.ZipFile(io.BytesIO(zip_call["bytes"])) as archive:
        assert sorted(archive.namelist()) == ["DemoApp.exe", "README.txt"]

    assert yml_call["remote_name"] == "DemoApp_1.2.3.yml"
    assert yml_call["overwrite_node_id"] == ""
    yml = parse_appitem_raw(yml_call["bytes"].decode("utf-8"))
    assert yml["Name"] == "DemoApp 主控"
    assert yml["Uri"] == "DemoApp"
    assert yml["Version"] == "1.2.3"
    assert yml["InitFile"] == "DemoApp.exe"
    assert yml["Description"] == "一体化仿真主控软件"
    assert yml["Category"] == "主控软件"
    assert yml["AppItemTypeCode"] == 3
    assert yml["Size"].endswith(("B", "KB", "MB"))
    assert result["remote"]["zip"]["name"] == "DemoApp_1.2.3.zip"
    assert result["remote"]["yml"]["name"] == "DemoApp_1.2.3.yml"
    assert result["remote"]["yml"]["updated"] is False


def test_push_dingtalk_updates_existing_yml_and_keeps_unknown_fields(tmp_path):
    existing_yml = (
        "Name: 旧名称\n"
        "Uri: DemoApp\n"
        "Version: 1.2.3\n"
        "InitFile: DemoApp.exe\n"
        "Description: 旧描述应被刷新\n"
        "IconDept: keep-icon.png\n"
        "CustomField: keep-me\n"
    )
    fake = FakeDingTalk(
        entries=[{"node_id": "yml-old", "name": "DemoApp_1.2.3.yml", "text": existing_yml}]
    )
    service, _store, _root = _setup(tmp_path, fake)
    result = service.push("inst-rts", "src-dd")
    assert result["remote"]["yml"]["updated"] is True
    assert result["remote"]["yml"]["node_id"] == "yml-old"
    yml_call = fake.upload_calls[1]
    assert yml_call["overwrite_node_id"] == "yml-old"
    merged = parse_appitem_raw(yml_call["bytes"].decode("utf-8"))
    assert merged["Name"] == "DemoApp 主控"
    assert merged["Description"] == "一体化仿真主控软件"
    assert merged["IconDept"] == "keep-icon.png"
    assert merged["CustomField"] == "keep-me"
    assert merged["AppItemTypeCode"] == 3


def test_push_dingtalk_refuses_to_overwrite_multi_item_existing_yml(tmp_path):
    existing = "AppList:\n- Name: A\n  Version: 1.0\n- Name: B\n  Version: 2.0\n"
    fake = FakeDingTalk(
        entries=[{"node_id": "yml-multi", "name": "DemoApp_1.2.3.yml", "text": existing}]
    )
    service, _store, _root = _setup(tmp_path, fake)
    with pytest.raises(AppError) as info:
        service.push("inst-rts", "src-dd")
    assert info.value.code == CODE_PUBLISH_FAILED
    assert "多个" in info.value.message or "校验" in info.value.message
    assert fake.upload_calls == []
    assert [item["node_id"] for item in fake.entries] == ["yml-multi"]


def test_push_dingtalk_rejects_truncated_folder_listing(tmp_path):
    fake = FakeDingTalk()
    fake.truncated = True
    service, _store, _root = _setup(tmp_path, fake)
    with pytest.raises(AppError) as info:
        service.push("inst-rts", "src-dd")
    assert info.value.code == CODE_PUBLISH_FAILED
    assert "无法可靠检查同名文件" in info.value.message
    assert fake.upload_calls == []


def test_push_dingtalk_updates_existing_yaml_without_creating_duplicate_yml(tmp_path):
    existing_yaml = "Name: 旧名称\nUri: DemoApp\nVersion: 1.2.3\nInitFile: DemoApp.exe\n"
    fake = FakeDingTalk(
        entries=[{"node_id": "yaml-old", "name": "DemoApp_1.2.3.yaml", "text": existing_yaml}]
    )
    service, _store, _root = _setup(tmp_path, fake)
    result = service.push("inst-rts", "src-dd")
    yml_call = fake.upload_calls[1]
    assert yml_call["overwrite_node_id"] == "yaml-old"
    assert yml_call["remote_name"] == "DemoApp_1.2.3.yaml"
    assert result["remote"]["yml"]["name"] == "DemoApp_1.2.3.yaml"
    assert result["remote"]["yml"]["updated"] is True
    assert [item["name"] for item in fake.entries if item["name"].endswith(".yml")] == []


def test_push_dingtalk_rejects_existing_same_name_zip(tmp_path):
    fake = FakeDingTalk(
        entries=[{"node_id": "zip-old", "name": "DemoApp_1.2.3.zip", "text": ""}]
    )
    service, _store, _root = _setup(tmp_path, fake)
    with pytest.raises(AppError) as info:
        service.push("inst-rts", "src-dd")
    assert info.value.code == CODE_PUBLISH_FAILED
    assert "同名应用包" in info.value.message
    assert fake.upload_calls == []
    assert [item["node_id"] for item in fake.entries] == ["zip-old"]


def test_push_dingtalk_rolls_back_zip_when_yml_upload_fails(tmp_path):
    fake = FakeDingTalk()
    fake.fail_on_upload_index = 1  # 第二次上传（yml）失败
    service, _store, _root = _setup(tmp_path, fake)
    with pytest.raises(AppError) as info:
        service.push("inst-rts", "src-dd")
    assert info.value.code == CODE_PUBLISH_FAILED
    assert "AppItem yml" in info.value.message
    assert "回滚" in info.value.message
    uploaded_zip_node = "uploaded-1"
    assert fake.deleted == [uploaded_zip_node]
    assert fake.entries == []


def test_push_dingtalk_requires_auth_folder_and_integration(tmp_path):
    fake = FakeDingTalk()
    service, store, _root = _setup(tmp_path, fake)
    store.execute(
        "UPDATE sources SET auth_id = '' WHERE id = 'src-dd'"
    )
    with pytest.raises(AppError) as info:
        service.push("inst-rts", "src-dd")
    assert info.value.code == CODE_PUBLISH_FAILED
    assert "授权" in info.value.message

    credentials = Credentials(tmp_path / "config" / "credentials.json")
    paths = AppPaths(tmp_path / "data")
    plain = PublishingService(store, paths, credentials)
    with pytest.raises(AppError) as info:
        plain.push("inst-rts", "src-dd")
    assert info.value.code == CODE_PUBLISH_FAILED


def test_push_dingtalk_wiki_root_passes_workspace_and_space_type(tmp_path):
    fake = FakeDingTalk()
    service, _store, _root = _setup(
        tmp_path,
        fake,
        source_overrides={
            "space_type": "orgWikiSpace",
            "space_id": "ws-1",
            "space_name": "示例知识库",
            "root_folder_id": "",
            "folder_id": "",
            "url": "dingtalk://ws-1/",
        },
    )
    result = service.push("inst-rts", "src-dd")
    assert result["protocol"] == "dingtalk"
    assert len(fake.upload_calls) == 2
    zip_call, yml_call = fake.upload_calls
    for call in (zip_call, yml_call):
        assert call["space_type"] == "orgWikiSpace"
        assert call["space_id"] == "ws-1"
        assert call["folder_id"] == ""
    assert fake.list_folder_calls[0] == {
        "account_id": "dd-1",
        "folder_id": "",
        "space_id": "ws-1",
        "space_type": "orgWikiSpace",
    }
    assert result["remote"]["zip"]["name"] == "DemoApp_1.2.3.zip"
    assert result["remote"]["yml"]["name"] == "DemoApp_1.2.3.yml"


def test_push_dingtalk_wiki_existing_yml_uses_overwrite_node(tmp_path):
    existing_yml = (
        "Name: 旧名称\n"
        "Uri: DemoApp\n"
        "Version: 1.2.3\n"
        "InitFile: DemoApp.exe\n"
        "CustomField: keep-me\n"
    )
    fake = FakeDingTalk(
        entries=[{"node_id": "wiki-yml-old", "name": "DemoApp_1.2.3.yml", "text": existing_yml}]
    )
    service, _store, _root = _setup(
        tmp_path,
        fake,
        source_overrides={
            "space_type": "orgWikiSpace",
            "space_id": "ws-1",
            "space_name": "示例知识库",
            "root_folder_id": "",
            "folder_id": "wiki-dir",
            "url": "dingtalk://ws-1/wiki-dir",
        },
    )
    result = service.push("inst-rts", "src-dd")
    assert result["remote"]["yml"]["updated"] is True
    assert result["remote"]["yml"]["node_id"] == "wiki-yml-old"
    yml_call = fake.upload_calls[1]
    assert yml_call["overwrite_node_id"] == "wiki-yml-old"
    assert yml_call["space_type"] == "orgWikiSpace"
    assert yml_call["space_id"] == "ws-1"
    merged = parse_appitem_raw(yml_call["bytes"].decode("utf-8"))
    assert merged["CustomField"] == "keep-me"
    assert merged["Name"] == "DemoApp 主控"


def test_push_dingtalk_wiki_rolls_back_zip_with_workspace_when_yml_fails(tmp_path):
    fake = FakeDingTalk()
    fake.fail_on_upload_index = 1
    service, _store, _root = _setup(
        tmp_path,
        fake,
        source_overrides={
            "space_type": "orgWikiSpace",
            "space_id": "ws-1",
            "space_name": "示例知识库",
            "root_folder_id": "",
            "folder_id": "",
            "url": "dingtalk://ws-1/",
        },
    )
    with pytest.raises(AppError) as info:
        service.push("inst-rts", "src-dd")
    assert info.value.code == CODE_PUBLISH_FAILED
    assert "回滚" in info.value.message
    assert fake.delete_calls == [
        {
            "account_id": "dd-1",
            "node_id": "uploaded-1",
            "space_id": "ws-1",
            "space_type": "orgWikiSpace",
        }
    ]
