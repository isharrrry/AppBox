"""P4 仓库：解锁规则、旧源解析、目录缓存/离线/条件 GET、并发合并、配置导入导出。"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest

from apphub_apps_lib.outbound.app_paths import AppPaths
from apphub_apps_lib.outbound.credentials import Credentials
from apphub_apps_lib.outbound.sqlite_catalog.repository_store import RepositoryStore
from apphub_apps_lib.outbound.sqlite_catalog.store import SqliteStore
from apphub_apps_lib.outbound.sqlite_catalog.transfer_store import TransferStore
from apphub_apps_lib.repositories import client as repository_client
from apphub_apps_lib.repositories.usecase import RepositoryService
from apphub.application.shared.errors import (
    CODE_CONFIG_INVALID,
    CODE_REPO_LOCKED,
    AppError,
)

APPBOX_YAML = """\
AppList:
  - Name: Demo
    Uri: Demo
    Version: "1.0"
    InitFile: demo.exe
    Description: 演示应用
    Category: 演示
    AppItemTypeCode: 0
    Size: 3 MB
  - Name: Tool
    Uri: Tool
    Version: "2.0"
    InitFile: tool.bin
    Description: 单文件
    Category: 工具
    AppItemTypeCode: 2
    Size: 1 KB
"""


def make_env(tmp_path):
    store = SqliteStore(tmp_path / "apphub.sqlite3")
    credentials = Credentials(tmp_path / "config" / "credentials.json")
    paths = AppPaths(tmp_path / "data")
    service = RepositoryService(store, credentials, paths)
    return service, store, credentials


def add_source(
    service: RepositoryService,
    *,
    source_id: str = "src1",
    name: str = "测试源",
    url: str,
    protocol: str = "appbox",
    token: str = "tok",
    enabled: bool = True,
    is_public: bool = False,
    write_token: str = "",
):
    source = {
        "id": source_id,
        "name": name,
        "url": url,
        "protocol": protocol,
        "token": token,
        "enabled": enabled,
        "is_public": is_public,
    }
    if write_token:
        source["write_token"] = write_token
    return service.update_settings({"sources": [source]})


def write_local_appbox(root: Path, text: str = APPBOX_YAML) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    path = root / "ConfigAppList.yml"
    path.write_text(text, encoding="utf-8")
    return path


def start_server(handler):
    """启动本地可控假源；返回 (httpd, owner, base_url)。"""
    owner = SimpleNamespace(requests=[], handler=handler)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            headers = {key.lower(): value for key, value in self.headers.items()}
            owner.requests.append({"path": self.path, "headers": headers})
            status, resp_headers, body = owner.handler(owner, self.path, headers)
            self.send_response(status)
            for key, value in (resp_headers or {}).items():
                self.send_header(key, value)
            if not any(key.lower() == "content-length" for key in (resp_headers or {})):
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def log_message(self, *args):  # noqa: D401
            return

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.owner = owner
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    return httpd, owner, base


def stop_server(httpd):
    httpd.shutdown()
    httpd.server_close()


def test_unlock_rules_require_enabled_source_and_token(tmp_path):
    service, _, credentials = make_env(tmp_path)
    assert service.settings()["unlocked"] is False
    # 有源但没令牌：未解锁
    add_source(service, url="http://127.0.0.1:1/ws", token="")
    assert service.settings()["unlocked"] is False
    # 默认仓库令牌 + 启用源：解锁
    settings = service.update_settings({"token": "repo-secret"})
    assert settings["unlocked"] is True
    assert credentials.get("repo-default") == "repo-secret"
    # 源禁用后即使有默认令牌也锁定
    add_source(service, url="http://127.0.0.1:1/ws", token="", enabled=False)
    assert service.settings()["unlocked"] is False
    # 没有任何源，仅有默认令牌仍锁定
    service.update_settings({"sources": []})
    assert service.settings()["unlocked"] is False


def test_settings_masks_tokens_and_stores_credentials(tmp_path):
    service, _, credentials = make_env(tmp_path)
    settings = add_source(
        service,
        url="http://127.0.0.1:1/ws",
        token="secret1234",
        write_token="write5678",
    )
    assert settings["unlocked"] is True
    assert credentials.get("source-src1") == "secret1234"
    assert credentials.get("source-src1-write") == "write5678"
    source = settings["sources"][0]
    assert source["token_mask"] == "****1234"
    assert source["write_token_mask"] == "****5678"
    assert source["has_token"] is True
    assert source["has_write_token"] is True
    dumped = json.dumps(settings, ensure_ascii=False)
    assert "secret1234" not in dumped
    assert "write5678" not in dumped


def test_local_appbox_refresh_parses_items_and_download_urls(tmp_path):
    service, _, _ = make_env(tmp_path)
    source_dir = tmp_path / "appboxws"
    write_local_appbox(source_dir)
    add_source(service, url=str(source_dir), token="tok")
    result = service.refresh("src1")
    assert result["refreshed"][0]["ok"] is True
    assert result["refreshed"][0]["count"] == 2

    catalog = service.list_catalog()
    assert catalog["unlocked"] is True
    assert catalog["total"] == 2
    by_key = {item["app_key"]: item for item in catalog["items"]}
    assert by_key["Demo"]["item_type"] == 0
    assert by_key["Demo"]["size_text"] == "3 MB"
    assert by_key["Tool"]["init_file"] == "tool.bin"

    resolved_app = service.resolve_download("src1", "Demo", "1.0")
    assert resolved_app["url"].endswith("Demo_1.0.zip")
    resolved_file = service.resolve_download("src1", "Tool", "2.0")
    assert resolved_file["url"].endswith("tool.bin")


def test_public_source_chinese_path_and_manual_item_lifecycle(tmp_path):
    service, _, _ = make_env(tmp_path)
    server, owner, base = start_server(lambda *args: (200, {}, APPBOX_YAML.encode()))
    try:
        url = base + "/测试/ConfigAppList.yml"
        add_source(service, url=url, token="", is_public=True)
        assert service.settings()["unlocked"] is True
        manual = {"source_id": "src1", "app_key": "手动示例", "version": "1.2",
                  "download_url": base + "/测试/示例.zip"}
        assert service.add_manual_item(manual)["name"] == "手动示例"
        assert service.refresh("src1")["refreshed"][0]["ok"]
        assert owner.requests[0]["path"] == "/%E6%B5%8B%E8%AF%95/ConfigAppList.yml"
        assert "authorization" not in owner.requests[0]["headers"]
        assert service.resolve_download("src1", "Demo", "1.0")["url"] == (
            base + "/%E6%B5%8B%E8%AF%95/Demo_1.0.zip")
        assert service.list_catalog(q="手动示例")["items"][0]["manual"]
        assert service.resolve_download("src1", "手动示例", "1.2")["url"] == manual["download_url"]
        with pytest.raises(AppError, match="已登记"):
            service.resolve_download("src1", "手动示例", "1.2", url="https://other.test/a.zip")
        remote = {**manual, "app_key": "Demo", "version": "1.0"}
        with pytest.raises(AppError, match="远端"):
            service.add_manual_item(remote)
        with pytest.raises(AppError, match="远端"):
            service.remove_manual_item(remote)
        assert service.remove_manual_item(manual)["removed"]
        assert service.list_catalog()["total"] == 2
        add_source(service, url=base + "/其他", token="", is_public=True)
        assert service.list_catalog()["total"] == 0
    finally:
        stop_server(server)


@pytest.mark.parametrize("target", ["https://other.test/demo.zip", "https://repo.test:88/demo.zip",
                                    "http://repo.test/demo.zip", "https://repo.test/run.exe",
                                    "https://user@repo.test/a.zip"])
def test_manual_item_requires_same_origin_zip(tmp_path, target):
    service, _, _ = make_env(tmp_path)
    add_source(service, url="https://repo.test", token="tok")
    with pytest.raises(AppError):
        service.add_manual_item({"source_id": "src1", "app_key": "demo", "version": "1",
                                 "download_url": target})
    assert not service.list_catalog()["items"]


def test_manual_item_rejects_non_http_download_url(tmp_path):
    service, _, _ = make_env(tmp_path)
    add_source(service, url="https://repo.example.test/apps", token="tok")
    with pytest.raises(AppError, match=r"HTTP\(S\)"):
        service.add_manual_item({
            "source_id": "src1", "app_key": "demo", "version": "1",
            "download_url": "file:///C:/secret.zip",
        })


def test_repository_locked_blocks_catalog_and_refresh(tmp_path):
    service, _, _ = make_env(tmp_path)
    add_source(service, url=str(tmp_path / "ws"), token="")
    with pytest.raises(AppError) as exc:
        service.list_catalog()
    assert exc.value.code == CODE_REPO_LOCKED
    with pytest.raises(AppError) as exc2:
        service.refresh()
    assert exc2.value.code == CODE_REPO_LOCKED


def test_refresh_failure_keeps_old_catalog_and_marks_stale(tmp_path):
    service, _, _ = make_env(tmp_path)
    source_dir = tmp_path / "appboxws"
    listing = write_local_appbox(source_dir)
    add_source(service, url=str(source_dir), token="tok")
    assert service.refresh("src1")["refreshed"][0]["ok"] is True
    last_ok = service.settings()["sources"][0]["last_ok_at"]
    assert last_ok is not None

    listing.unlink()
    failed = service.refresh("src1")["refreshed"][0]
    assert failed["ok"] is False
    assert failed["count"] == 2
    catalog = service.list_catalog()
    assert catalog["total"] == 2
    assert catalog["sources"][0]["stale"] is True
    assert catalog["sources"][0]["last_error"]
    assert catalog["sources"][0]["last_ok_at"] == last_ok


def test_conditional_get_304_skips_parsing_and_public_source_skips_token(
    tmp_path, monkeypatch
):
    service, _, _ = make_env(tmp_path)
    body = APPBOX_YAML.encode("utf-8")

    def handler(owner, path, headers):
        if headers.get("if-none-match") == '"v1"':
            return 304, {"ETag": '"v1"'}, b""
        return 200, {"ETag": '"v1"', "Content-Type": "text/yaml"}, body

    httpd, owner, base = start_server(handler)
    try:
        add_source(
            service,
            url=base + "/ws",
            token="should-not-send",
            is_public=True,
        )
        parsed_calls = {"n": 0}
        original_parse = repository_client.parse_appbox_catalog

        def counting_parse(text):
            parsed_calls["n"] += 1
            return original_parse(text)

        monkeypatch.setattr(repository_client, "parse_appbox_catalog", counting_parse)
        first = service.refresh_source("src1")
        second = service.refresh_source("src1")
        assert first["ok"] is True and first["count"] == 2
        assert second["ok"] is True and second["count"] == 2
        assert parsed_calls["n"] == 1
        assert len(owner.requests) == 2
        assert owner.requests[0]["path"] == "/ws/ConfigAppList.yml"
        assert owner.requests[0]["headers"].get("authorization") is None
        assert owner.requests[1]["headers"].get("if-none-match") == '"v1"'
        meta = RepositoryStore(service._store).get_meta("src1")
        assert meta["etag"] == '"v1"'
        assert meta["entry_count"] == 2
    finally:
        stop_server(httpd)


def test_content_sha_unchanged_skips_parsing_once(tmp_path, monkeypatch):
    service, _, _ = make_env(tmp_path)
    source_dir = tmp_path / "appboxws"
    write_local_appbox(source_dir)
    add_source(service, url=str(source_dir), token="tok")
    calls = {"n": 0}
    original = repository_client.parse_appbox_catalog

    def counting_parse(text):
        calls["n"] += 1
        return original(text)

    monkeypatch.setattr(repository_client, "parse_appbox_catalog", counting_parse)
    assert service.refresh_source("src1")["ok"] is True
    assert service.refresh_source("src1")["ok"] is True
    assert calls["n"] == 1
    meta = RepositoryStore(service._store).get_meta("src1")
    assert meta["content_sha"]
    assert meta["entry_count"] == 2


def test_concurrent_refresh_same_source_coalesced(tmp_path, monkeypatch):
    service, _, _ = make_env(tmp_path)
    source_dir = tmp_path / "appboxws"
    write_local_appbox(source_dir)
    add_source(service, url=str(source_dir), token="tok")
    calls = {"fetch": 0, "parse": 0}
    lock = threading.Lock()
    original_fetch = repository_client.fetch_appbox_catalog
    original_parse = repository_client.parse_appbox_catalog

    def slow_fetch(*args, **kwargs):
        with lock:
            calls["fetch"] += 1
        time.sleep(0.15)
        return original_fetch(*args, **kwargs)

    def slow_parse(text):
        with lock:
            calls["parse"] += 1
        time.sleep(0.15)
        return original_parse(text)

    monkeypatch.setattr(repository_client, "fetch_appbox_catalog", slow_fetch)
    monkeypatch.setattr(repository_client, "parse_appbox_catalog", slow_parse)
    results: list[dict] = []

    def worker():
        results.append(service.refresh_source("src1"))

    threads = [threading.Thread(target=worker) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    assert len(results) == 3
    assert all(item["ok"] for item in results)
    assert calls["fetch"] == 1
    assert calls["parse"] == 1


def test_native_catalog_pagination_and_package_url(tmp_path):
    service, _, _ = make_env(tmp_path)

    def handler(owner, path, headers):
        parsed = urlparse(path)
        query = parse_qs(parsed.query)
        assert headers.get("authorization") == "Bearer native-secret"
        if parsed.path == "/v1/catalog":
            page = int(query.get("page", ["1"])[0])
            if page == 1:
                payload = {
                    "items": [
                        {
                            "app_key": "demo",
                            "name": "Demo",
                            "version": "1.0",
                            "category": "演示",
                            "description": "desc",
                            "entry": "demo.exe",
                            "digest": "deadbeef",
                            "size_bytes": 2048,
                            "filename": "demo_1.0.zip",
                        }
                    ],
                    "next_page": 2,
                }
            else:
                payload = {
                    "items": [
                        {
                            "app_key": "tool",
                            "name": "Tool",
                            "version": "2.0",
                            "category": "工具",
                            "digest": "cafebabe",
                            "size_bytes": 10,
                            "filename": "tool.bin",
                        }
                    ],
                    "next_page": None,
                }
            raw = json.dumps(payload).encode("utf-8")
            return 200, {"Content-Type": "application/json", "ETag": '"nat-v1"'}, raw
        return 404, {}, b"not found"

    httpd, owner, base = start_server(handler)
    try:
        add_source(
            service,
            url=base,
            protocol="native",
            token="native-secret",
            is_public=False,
        )
        result = service.refresh_source("src1")
        assert result["ok"] is True
        assert result["count"] == 2
        assert len(owner.requests) == 2
        catalog = service.list_catalog()
        by_key = {item["app_key"]: item for item in catalog["items"]}
        assert by_key["demo"]["digest"] == "deadbeef"
        assert by_key["tool"]["size_text"].endswith(("B", "KB"))
        resolved = service.resolve_download("src1", "demo", "1.0")
        assert resolved["url"] == base + "/v1/packages/deadbeef"
        assert resolved["digest"] == "deadbeef"
    finally:
        stop_server(httpd)


def test_config_export_hides_secrets_by_default(tmp_path):
    service, _, _ = make_env(tmp_path)
    add_source(
        service,
        url="http://127.0.0.1:1/ws",
        token="read-secret-1234",
        write_token="write-secret-5678",
    )
    service.update_settings({"token": "default-secret-9999"})
    plain = service.export_config()["text"]
    assert "read-secret-1234" not in plain
    assert "write-secret-5678" not in plain
    assert "default-secret-9999" not in plain
    parsed = json.loads(plain)
    assert parsed["format"] == "apphub-config-v1"
    assert parsed["sources"][0]["id"] == "src1"
    assert "token" not in parsed["sources"][0]

    secret = json.loads(service.export_config(include_secrets=True)["text"])
    assert secret["sources"][0]["token"] == "read-secret-1234"
    assert secret["sources"][0]["write_token"] == "write-secret-5678"
    assert secret["default_token"] == "default-secret-9999"


def test_config_preview_reports_diff_without_modifying(tmp_path):
    service, _, _ = make_env(tmp_path)
    service.update_settings(
        {
            "sources": [
                {"id": "a", "name": "A", "url": "http://a", "protocol": "appbox", "token": "old-a"},
                {"id": "c", "name": "C", "url": "http://c", "protocol": "appbox", "token": "tok-c"},
            ]
        }
    )
    text = json.dumps(
        {
            "format": "apphub-config-v1",
            "sources": [
                {"id": "a", "name": "A", "url": "http://a-new", "protocol": "appbox", "token": "new-a"},
                {"id": "b", "name": "B", "url": "http://b", "protocol": "native", "token": "tok-b"},
            ],
            "default_token": "new-default",
        }
    )
    preview = service.preview_config(text)
    assert preview["added"] == ["b"]
    assert preview["updated"] == ["a"]
    assert preview["removed"] == ["c"]
    assert any(
        change["source_id"] == "a"
        and change["field"] == "token"
        and change["action"] == "set"
        for change in preview["token_changes"]
    )
    assert any(
        change["field"] == "default_token" and change["action"] == "set"
        for change in preview["token_changes"]
    )
    # 预览不改动现有配置
    assert [item["id"] for item in service.settings()["sources"]] == ["a", "c"]


def test_config_import_backup_and_restore_roundtrip(tmp_path):
    service, _, credentials = make_env(tmp_path)
    add_source(service, source_id="a", name="A", url="http://a", token="tok-a")
    service.update_settings({"token": "default-a"})
    new_text = json.dumps(
        {
            "format": "apphub-config-v1",
            "sources": [
                {"id": "b", "name": "B", "url": "http://b", "protocol": "appbox", "token": "tok-b"}
            ],
            "default_token": "default-b",
        }
    )
    # confirm 不是 true 时只返回预览
    preview = service.import_config(new_text, confirm=False)
    assert preview["added"] == ["b"]
    assert [item["id"] for item in service.settings()["sources"]] == ["a"]

    applied = service.import_config(new_text, confirm=True)
    assert [item["id"] for item in applied["sources"]] == ["b"]
    assert credentials.get("source-b") == "tok-b"
    assert credentials.get("repo-default") == "default-b"
    assert credentials.get("config-backup")

    restored = service.restore_config()
    assert [item["id"] for item in restored["sources"]] == ["a"]
    assert credentials.get("source-a") == "tok-a"
    assert credentials.get("repo-default") == "default-a"


def test_config_invalid_keeps_original_state(tmp_path):
    service, _, credentials = make_env(tmp_path)
    add_source(service, source_id="a", name="A", url="http://a", token="tok-a")
    before = service.settings()
    with pytest.raises(AppError) as exc:
        service.import_config("{not-json", confirm=True)
    assert exc.value.code == CODE_CONFIG_INVALID
    after = service.settings()
    assert [item["id"] for item in after["sources"]] == ["a"]
    assert credentials.get("source-a") == "tok-a"
    assert not credentials.get("config-backup")

    with pytest.raises(AppError) as exc2:
        service.preview_config(json.dumps({"format": "bad", "sources": []}))
    assert exc2.value.code == CODE_CONFIG_INVALID
    assert service.settings()["sources"] == before["sources"]


def test_restore_clears_tokens_absent_before_import(tmp_path):
    service, _, credentials = make_env(tmp_path)
    add_source(service, source_id="a", name="A", url="http://a", token="")
    assert service.settings()["has_token"] is False
    new_text = json.dumps(
        {
            "format": "apphub-config-v1",
            "sources": [
                {"id": "b", "name": "B", "url": "http://b", "protocol": "appbox", "token": "tok-b"}
            ],
            "default_token": "def-b",
        }
    )
    service.import_config(new_text, confirm=True)
    assert credentials.get("repo-default") == "def-b"
    restored = service.restore_config()
    assert restored["has_token"] is False
    assert not credentials.get("repo-default")
    assert [item["id"] for item in restored["sources"]] == ["a"]


def test_config_import_pauses_transfers_of_removed_sources(tmp_path):
    service, store, credentials = make_env(tmp_path)
    add_source(service, source_id="a", name="A", url="http://a", token="tok-a")
    transfers = TransferStore(store)
    transfers.insert(
        {
            "id": "task1",
            "source_id": "a",
            "app_key": "demo",
            "version": "1.0",
            "name": "Demo",
            "url": "http://a/demo.zip",
            "kind": "download",
            "state": "downloading",
            "part_path": str(tmp_path / "data" / "downloads" / "task1.part"),
            "target_path": str(tmp_path / "data" / "downloads" / "task1.download"),
            "total_bytes": 100,
            "received_bytes": 30,
        }
    )
    empty_text = json.dumps(
        {
            "format": "apphub-config-v1",
            "sources": [
                {"id": "b", "name": "B", "url": "http://b", "protocol": "appbox", "token": "tok-b"}
            ],
        }
    )
    service.import_config(empty_text, confirm=True)
    row = transfers.get("task1")
    assert row["state"] == "paused"
    assert row["speed_bps"] == pytest.approx(0.0)


def test_disabled_source_operations_rejected_with_repo_locked(tmp_path):
    service, _, _ = make_env(tmp_path)
    service.update_settings(
        {
            "sources": [
                {"id": "a", "name": "A", "url": "http://a", "protocol": "appbox", "token": "tok-a"},
                {
                    "id": "b",
                    "name": "B",
                    "url": "http://b",
                    "protocol": "appbox",
                    "token": "tok-b",
                    "enabled": False,
                },
            ]
        }
    )
    assert service.settings()["unlocked"] is True
    with pytest.raises(AppError) as exc:
        service.refresh_source("b")
    assert exc.value.code == CODE_REPO_LOCKED
    with pytest.raises(AppError) as exc2:
        service.list_catalog(source_id="b")
    assert exc2.value.code == CODE_REPO_LOCKED


def test_redirect_preserves_bearer_only_on_same_origin():
    other, peer, target = start_server(lambda *_: (200, {}, b"done"))

    def redirect(_owner, path, _headers):
        location = "/next" if path == "/start" else target + "/end"
        return 302, {"Location": location}, b""

    server, owner, base = start_server(redirect)
    try:
        assert repository_client.http_get(base + "/start", token="test")["body"] == b"done"
        assert owner.requests[1]["headers"]["authorization"] == "Bearer test"
        assert "authorization" not in peer.requests[0]["headers"]
    finally:
        stop_server(server)
        stop_server(other)


@pytest.mark.parametrize("via_import", [False, True])
def test_public_mode_forgets_private_tokens_and_does_not_unlock_other_sources(tmp_path, via_import):
    service, _, credentials = make_env(tmp_path)
    add_source(service, url="https://example.test", token="private", write_token="upload")
    config = {"sources": [
        {"id": "src1", "url": "https://example.test", "is_public": True},
        {"id": "other", "url": "https://other.test"},
    ]}
    if via_import:
        service.import_config(json.dumps(config), confirm=True)
    else:
        service.update_settings(config)
    assert not credentials.get("source-src1") and not credentials.get("source-src1-write")
    text = service.export_config(include_secrets=True)["text"]
    assert "private" not in text and "upload" not in text
    with pytest.raises(AppError) as exc:
        service.resolve_download("other", "demo", "1")
    assert exc.value.code == CODE_REPO_LOCKED
    assert service.list_catalog()["categories"] == []


def test_http_urls_encode_idn_host_and_unicode_path():
    from apphub.application.shared.urls import ascii_http_url
    assert ascii_http_url("https://例子.测试/测试/包.zip") == (
        "https://xn--fsqu00a.xn--0zwm56d/%E6%B5%8B%E8%AF%95/%E5%8C%85.zip")


def test_public_source_listing_hides_private_sources_without_credentials(tmp_path):
    service, _, _ = make_env(tmp_path)
    service.update_settings({"sources": [
        {"id": "public", "name": "公开", "url": "https://public.test", "is_public": True},
        {"id": "private", "name": "私有", "url": "https://private.test", "is_public": False},
    ]})
    result = service.list_catalog()
    assert [source["id"] for source in result["sources"]] == ["public"]
    assert result["total"] == 0


def test_grouped_catalog_paginates_keys_after_filtering_and_keeps_sources(tmp_path):
    service, store, _ = make_env(tmp_path)
    service.update_settings({"sources": [
        {"id": key, "url": f"https://{key}.test", "is_public": key != "private"}
        for key in ("main", "second", "private")
    ]})
    catalog = RepositoryStore(store)
    catalog.replace_catalog("main", [
        {"app_key": "app", "name": "App", "version": str(i), "category": "tools"}
        for i in range(55)
    ] + [{"app_key": "other", "name": "Other", "version": "1"}])
    for source in ("second", "private"):
        catalog.replace_catalog(source, [{"app_key": "app", "name": "Renamed", "version": "1"}])
    flat = service.list_catalog(page_size=1)
    assert flat["total"] == 57 and len(flat["items"]) == 1 and "version_total" not in flat
    page = service.list_catalog(grouped=True, page_size=1)
    assert page["total"] == 2 and page["version_total"] == 57
    assert len(page["items"]) == 56
    assert {item["source_id"] for item in page["items"]} == {"main", "second"}
    assert {item["app_key"] for item in page["items"]} == {"app"}
    next_page = service.list_catalog(grouped=True, page_size=1, page=2)
    assert [item["app_key"] for item in next_page["items"]] == ["other"]
    assert service.list_catalog(grouped=True, category="tools")["version_total"] == 55
    assert service.list_catalog(grouped=True, q="Renamed")["version_total"] == 1
    assert service.list_catalog(grouped=True, source_id="second")["version_total"] == 1


def test_appbox_icon_and_dates_preserve_source_metadata_and_skip_unsafe_images(tmp_path):
    service, _, _ = make_env(tmp_path)
    source = tmp_path / "work"
    write_local_appbox(source, APPBOX_YAML.replace("    Uri: Demo", """    Uri: Demo
    IconDept: data:image/jpeg;base64,iVBORw0KGgo=
    CreateTime: 2026-01-02 03:04:05
    UpdateTime: 2026-01-12"""))
    add_source(service, url=str(source))
    service.refresh("src1")
    demo, tool = service.list_catalog()["items"]
    assert demo["has_icon"] and "data:image" not in json.dumps(demo)
    assert demo["published_at"] == "2026-01-02 03:04:05"
    assert demo["updated_at"] == "2026-01-12" and demo["catalog_updated_at"] > 0
    assert not tool["has_icon"] and not tool["published_at"]
    assert service.get_catalog_icon("src1", "Demo", "1.0")[1] == "image/png"
    assert service.get_catalog_icon("src1", "Demo", "wrong") is None
    from apphub_apps_lib.repositories.model import catalog_icon
    for bad in ("file:///bad.png", "https://example.test/icon.png", "data:image/svg+xml;base64,AAAA",
                "data:image/png;base64,@@@@", "data:image/png;base64," + "A" * 262144):
        assert catalog_icon(bad) is None
    add_source(service, url=str(source), enabled=False)
    with pytest.raises(AppError):
        service.get_catalog_icon("src1", "Demo", "1.0")
