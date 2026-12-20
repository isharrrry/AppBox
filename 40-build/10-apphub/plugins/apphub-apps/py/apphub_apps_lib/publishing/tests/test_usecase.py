"""发布用例：快照与排除项、分享凭证、资源服务启停、目录/上传规则、推送。"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import socket
import stat
import threading
import zipfile
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from apphub_apps_lib.outbound import package_io
from apphub_apps_lib.outbound.app_paths import AppPaths
from apphub_apps_lib.outbound.credentials import Credentials
from apphub_apps_lib.outbound.sqlite_catalog.store import SqliteStore
from apphub_apps_lib.publishing.model import ResourceError
from apphub_apps_lib.publishing.usecase import PublishingService
from apphub.application.shared.errors import (
    CODE_APP_NOT_FOUND,
    CODE_PUBLISH_FAILED,
    CODE_REPO_AUTH,
    CODE_RESOURCE_OFF,
    AppError,
)


class FakeClock:
    def __init__(self, value: float = 1000.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value


def zip_bytes(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def insert_install(
    store: SqliteStore,
    install_id: str,
    app_id: str,
    path,
    *,
    version: str = "1.0.0",
    name: str | None = None,
    manifest_json: str = "",
) -> None:
    store.execute(
        """
        INSERT INTO installs
            (id, app_id, version, name, kind, install_path, entry, category,
             description, manifest_json, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            install_id,
            app_id,
            version,
            name or f"{app_id} 应用",
            "managed",
            str(path),
            "bin/app.exe",
            "工具",
            "演示",
            manifest_json,
            1.0,
            1.0,
        ),
    )


def insert_source(
    store: SqliteStore,
    source_id: str,
    url: str,
    *,
    protocol: str = "native",
    is_public: int = 0,
    write_token_ref: str = "",
    enabled: int = 1,
) -> None:
    store.execute(
        """
        INSERT INTO sources
            (id, name, url, protocol, is_public, read_token_ref, write_token_ref,
             has_write, enabled, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            source_id,
            source_id,
            url,
            protocol,
            is_public,
            "",
            write_token_ref,
            1 if write_token_ref else 0,
            enabled,
            1.0,
            1.0,
        ),
    )


@pytest.fixture()
def env(tmp_path):
    store = SqliteStore(tmp_path / "apphub.sqlite3")
    paths = AppPaths(tmp_path / "data")
    credentials = Credentials(tmp_path / "config" / "credentials.json")
    clock = FakeClock()
    app_root = tmp_path / "apps" / "demo"
    (app_root / "bin").mkdir(parents=True)
    (app_root / "bin" / "app.exe").write_bytes(b"EXE-A")
    (app_root / "README.txt").write_text("readme", encoding="utf-8")
    manifest = json.dumps(
        {
            "files": {
                "bin/app.exe": package_io.sha256_file(app_root / "bin" / "app.exe"),
                "README.txt": package_io.sha256_file(app_root / "README.txt"),
            }
        }
    )
    insert_install(
        store, "inst-demo", "demo", app_root, version="1.0.0", manifest_json=manifest
    )
    service = PublishingService(store, paths, credentials, clock=clock)
    return service, store, paths, credentials, clock, app_root


def _write_zip_bytes(path, data: bytes):
    path.write_bytes(data)


# ---------------------------------------------------------------- 快照


def test_create_snapshot_excludes_secrets_logs_user_data(env):
    service, store, paths, _, _, root = env
    (root / ".env").write_text("SECRET=1", encoding="utf-8")
    (root / "run.log").write_text("log", encoding="utf-8")
    (root / "logs").mkdir()
    (root / "logs" / "out.txt").write_text("x", encoding="utf-8")
    (root / "node_modules").mkdir()
    (root / "node_modules" / "lib.js").write_text("x", encoding="utf-8")
    (root / "user.db").write_bytes(b"user data")

    view = service.create_snapshot("inst-demo")
    assert view["install_id"] == "inst-demo"
    assert view["name"] == "demo 应用"
    assert view["version"] == "1.0.0"
    assert view["category"] == "工具"
    assert view["visible"] is True
    assert view["deleted_at"] is None
    assert len(view["digest"]) == 64
    assert view["filename"] == f"{view['digest']}.zip"

    snapshot = paths.published / f"{view['digest']}.zip"
    assert snapshot.is_file()
    with zipfile.ZipFile(snapshot) as archive:
        assert sorted(archive.namelist()) == ["README.txt", "bin/app.exe"]

    # 同内容重复发布幂等
    again = service.create_snapshot("inst-demo")
    assert again["id"] == view["id"]
    assert len(service.list_items()) == 1


def test_create_snapshot_same_version_different_content_fails(env):
    service, store, paths, _, _, root = env
    first = service.create_snapshot("inst-demo")
    (root / "bin" / "app.exe").write_bytes(b"EXE-B")
    with pytest.raises(AppError) as info:
        service.create_snapshot("inst-demo")
    assert info.value.code == CODE_PUBLISH_FAILED
    assert "版本" in info.value.message
    assert len(service.list_items()) == 1


def test_create_snapshot_missing_install_raises(env):
    service, *_ = env
    with pytest.raises(AppError) as info:
        service.create_snapshot("nope")
    assert info.value.code == CODE_APP_NOT_FOUND


def test_create_snapshot_with_install_manifest_excludes_modified_files(tmp_path):
    store = SqliteStore(tmp_path / "apphub.sqlite3")
    paths = AppPaths(tmp_path / "data")
    root = tmp_path / "app"
    root.mkdir()
    (root / "app.exe").write_bytes(b"program")
    (root / "config.ini").write_text("original", encoding="utf-8")
    manifest = json.dumps(
        {
            "files": {
                "app.exe": package_io.sha256_file(root / "app.exe"),
                "config.ini": package_io.sha256_file(root / "config.ini"),
            }
        }
    )
    insert_install(store, "inst-1", "demo", root, manifest_json=manifest)
    (root / "config.ini").write_text("user changed", encoding="utf-8")
    (root / "new.db").write_bytes(b"user")
    service = PublishingService(
        store, paths, Credentials(tmp_path / "credentials.json")
    )
    view = service.create_snapshot("inst-1")
    with zipfile.ZipFile(paths.published / f"{view['digest']}.zip") as archive:
        assert archive.namelist() == ["app.exe"]


# ---------------------------------------------------------------- 分享凭证


def test_create_share_returns_plaintext_once_and_stores_hash(env):
    service, store, _, credentials, _, _ = env
    result = service.create_share(
        label="同事", permission="read", scopes=["demo"], expires_in_s=60
    )
    share = result["share"]
    config = json.loads(result["config_text"])
    token = config["token"]
    assert config["permission"] == "read"
    assert config["url"].startswith("http://")
    assert config["format"] == "apphub-config-v1"
    assert config["sources"][0]["url"] == config["url"]
    assert config["default_token"] == token
    assert "token_hash" not in share
    assert share["token_prefix"] == token[:8]
    assert share["scopes"] == ["demo"]
    row = store.query_one("SELECT * FROM shares WHERE id = ?", (share["id"],))
    assert row["token_hash"] == hashlib.sha256(token.encode()).hexdigest()
    assert token not in json.dumps(service.status(), ensure_ascii=False)


def test_revoke_and_expire_share_take_effect_immediately(env):
    service, _, _, _, clock, _ = env
    first = service.create_share(permission="read", expires_in_s=10)
    token = json.loads(first["config_text"])["token"]
    assert service.resource_authorize(token).id == first["share"]["id"]

    revoked = service.revoke_share(first["share"]["id"])
    assert revoked["revoked_at"] is not None
    with pytest.raises(ResourceError) as info:
        service.resource_authorize(token)
    assert info.value.status == 401

    second = service.create_share(permission="read", expires_in_s=10)
    token2 = json.loads(second["config_text"])["token"]
    clock.value += 11
    with pytest.raises(ResourceError) as info:
        service.resource_authorize(token2)
    assert info.value.status == 401
    with pytest.raises(ResourceError):
        service.resource_authorize("")


def test_create_share_validates_permission_and_expiry(env):
    service, *_ = env
    with pytest.raises(AppError):
        service.create_share(permission="admin")
    with pytest.raises(AppError):
        service.create_share(permission="read", expires_in_s=0)


# ---------------------------------------------------------------- 资源服务生命周期


def test_settings_start_stop_reload_lifecycle(env):
    service, store, *_ = env
    status = service.status()
    assert status["settings"] == {
        "enabled": False,
        "bind_host": "0.0.0.0",
        "bind_port": 7500,
        "allow_upload": False,
        "public_url": "",
    }
    assert status["server"]["running"] is False

    updated = service.update_settings(
        {"enabled": True, "bind_host": "127.0.0.1", "bind_port": 0, "allow_upload": True}
    )
    assert updated["settings"]["enabled"] is True
    assert updated["settings"]["allow_upload"] is True
    assert updated["server"]["running"] is True
    port = updated["server"]["port"]
    assert port > 0
    # 配置页里 bind_port 仍是 0（随系统分配），实际端口由 server 报出
    assert updated["settings"]["bind_port"] == 0

    stopped = service.stop()
    assert stopped["running"] is False
    started = service.start()
    assert started["running"] is True
    reloaded = service.reload()
    assert reloaded["running"] is True

    disabled = service.update_settings({"enabled": False})
    assert disabled["server"]["running"] is False
    assert disabled["settings"]["enabled"] is False


def _occupy_port() -> tuple[socket.socket, int]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    return sock, sock.getsockname()[1]


def test_port_conflict_raises_and_keeps_original_state(env):
    service, store, *_ = env
    sock, busy_port = _occupy_port()
    try:
        with pytest.raises(AppError) as info:
            service.update_settings(
                {"enabled": True, "bind_host": "127.0.0.1", "bind_port": busy_port}
            )
        assert info.value.code == CODE_RESOURCE_OFF
        status = service.status()
        assert status["settings"]["enabled"] is False
        assert status["settings"]["bind_port"] == 7500
        assert status["server"]["running"] is False
        assert status["server"]["error"]
    finally:
        sock.close()

    # 已运行在旧地址时，改到冲突端口失败：旧监听继续保留
    running = service.update_settings(
        {"enabled": True, "bind_host": "127.0.0.1", "bind_port": 0}
    )
    old_port = running["server"]["port"]
    sock2, busy_port2 = _occupy_port()
    try:
        with pytest.raises(AppError) as info:
            service.update_settings({"bind_port": busy_port2})
        assert info.value.code == CODE_RESOURCE_OFF
        after = service.status()
        assert after["server"]["running"] is True
        assert after["server"]["port"] == old_port
        assert after["settings"]["bind_port"] == 0
    finally:
        sock2.close()
        service.stop()


# ---------------------------------------------------------------- 资源目录/上传


def test_resource_catalog_filters_visible_scopes_and_paginates(tmp_path):
    store = SqliteStore(tmp_path / "apphub.sqlite3")
    paths = AppPaths(tmp_path / "data")
    credentials = Credentials(tmp_path / "credentials.json")
    svc = PublishingService(store, paths, credentials)
    for app_id in ("demo", "other"):
        root = tmp_path / "apps" / app_id
        root.mkdir(parents=True)
        (root / "app.exe").write_bytes(f"exe-{app_id}".encode())
        insert_install(store, f"inst-{app_id}", app_id, root, version="1.0.0")

    svc.create_snapshot("inst-demo")  # v1.0.0
    demo_root = tmp_path / "apps" / "demo"
    (demo_root / "app.exe").write_bytes(b"exe-demo-v2")
    svc.create_snapshot("inst-demo", version="2.0.0")
    svc.create_snapshot("inst-other")
    # 隐藏项不进目录
    (demo_root / "app.exe").write_bytes(b"exe-demo-hidden")
    svc.create_snapshot("inst-demo", version="3.0.0", visible=False)

    all_share = svc.resource_authorize(
        json.loads(svc.create_share(permission="read")["config_text"])["token"]
    )
    page1 = svc.resource_catalog(all_share, page=1, page_size=2)
    assert page1["total"] == 3
    assert len(page1["items"]) == 2
    assert page1["next_page"] == 2
    page2 = svc.resource_catalog(all_share, page=2, page_size=2)
    assert len(page2["items"]) == 1
    assert page2["next_page"] is None
    first_item = page1["items"][0]
    assert set(
        ["app_key", "name", "version", "category", "description", "entry", "digest", "size_bytes", "filename"]
    ).issubset(first_item.keys())
    assert all(item["version"] != "3.0.0" for item in page1["items"] + page2["items"])

    scoped = svc.resource_authorize(
        json.loads(
            svc.create_share(permission="read", scopes=["demo"])["config_text"]
        )["token"]
    )
    scoped_catalog = svc.resource_catalog(scoped, page=1, page_size=50)
    assert scoped_catalog["total"] == 2
    assert all(item["app_key"] == "demo" for item in scoped_catalog["items"])

    # 下架：目录不可见，包 404，快照文件清理
    items = svc.list_items()
    demo_v1 = next(
        item for item in items if item["version"] == "1.0.0" and item["install_id"] == "inst-demo"
    )
    deleted = svc.delete_item(demo_v1["id"])
    assert deleted["visible"] is False
    assert deleted["deleted_at"] is not None
    assert not (paths.published / f"{demo_v1['digest']}.zip").exists()
    with pytest.raises(ResourceError) as info:
        svc.resource_package(all_share, demo_v1["digest"])
    assert info.value.status == 404


def test_resource_scope_denies_other_app_package(env):
    service, store, paths, _, _, root = env
    view = service.create_snapshot("inst-demo")
    scoped = service.resource_authorize(
        json.loads(
            service.create_share(permission="read", scopes=["other"])["config_text"]
        )["token"]
    )
    with pytest.raises(ResourceError) as info:
        service.resource_package(scoped, view["digest"])
    assert info.value.status == 403
    with pytest.raises(ResourceError) as info:
        service.resource_package(scoped, "not-a-digest")
    assert info.value.status == 404


def test_delete_item_waits_for_active_reader_before_cleanup(env):
    service, store, paths, _, _, root = env
    view = service.create_snapshot("inst-demo")
    snapshot = paths.published / f"{view['digest']}.zip"
    service.acquire_reader(view["digest"])

    service.delete_item(view["id"])
    # 还有读者：文件保留
    assert snapshot.is_file()
    service.release_reader(view["digest"])
    assert not snapshot.exists()


def test_resource_upload_rules_and_conflicts(env):
    service, store, paths, _, _, root = env
    service.update_settings(
        {"enabled": False, "bind_host": "127.0.0.1", "bind_port": 0, "allow_upload": False}
    )
    write_share = service.resource_authorize(
        json.loads(
            service.create_share(permission="write", scopes=["demo"])["config_text"]
        )["token"]
    )
    read_share = service.resource_authorize(
        json.loads(service.create_share(permission="read")["config_text"])["token"]
    )
    payload = zip_bytes({"apphub.yaml": b"schemaVersion: 1", "app.exe": b"one"})
    meta = {"app_key": "demo", "name": "Demo", "version": "1.0.0"}

    with pytest.raises(ResourceError) as info:
        service.resource_upload(write_share, meta, payload)
    assert info.value.status == 403
    assert info.value.code == "upload_disabled"

    service.update_settings({"allow_upload": True})
    with pytest.raises(ResourceError) as info:
        service.resource_upload(read_share, meta, payload)
    assert info.value.status == 403
    assert info.value.code == "forbidden"

    with pytest.raises(ResourceError) as info:
        service.resource_upload(write_share, {"app_key": "other", "version": "1.0.0"}, payload)
    assert info.value.status == 403

    with pytest.raises(ResourceError) as info:
        service.resource_upload(write_share, meta, b"not a zip")
    assert info.value.status == 400
    with pytest.raises(ResourceError) as info:
        service.resource_upload(write_share, {"app_key": "demo"}, payload)
    assert info.value.status == 400

    result = service.resource_upload(write_share, meta, payload)
    assert result == {
        "digest": hashlib.sha256(payload).hexdigest(),
        "app_key": "demo",
        "version": "1.0.0",
    }
    assert (paths.published / f"{result['digest']}.zip").read_bytes() == payload
    # 同名同版本同内容：幂等
    again = service.resource_upload(write_share, meta, payload)
    assert again == result
    assert len(service.list_items()) == 1
    # 同名同版本不同内容：409
    other_payload = zip_bytes({"app.exe": b"two"})
    with pytest.raises(ResourceError) as info:
        service.resource_upload(write_share, meta, other_payload)
    assert info.value.status == 409
    assert info.value.code == "conflict"


# ---------------------------------------------------------------- 推送


@contextmanager
def fake_http_server(status: int = 200, body: bytes = b'{"ok": true}', respond_404: bool = False):
    captured: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            captured.append(
                {
                    "path": self.path,
                    "headers": {key.lower(): value for key, value in self.headers.items()},
                    "body": raw,
                }
            )
            if respond_404:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}", captured
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2.0)


def test_push_native_uploads_zip_with_bearer_and_meta(env):
    service, store, paths, credentials, _, root = env
    credentials.set("write-ref", "secret-token")
    with fake_http_server() as (url, captured):
        insert_source(
            store, "src-native", url, protocol="native", write_token_ref="write-ref"
        )
        result = service.push("inst-demo", "src-native")
        assert len(captured) == 1
        req = captured[0]
        assert req["path"] == "/v1/uploads"
        assert req["headers"]["authorization"] == "Bearer secret-token"
        meta = json.loads(base64.b64decode(req["headers"]["x-app-meta"]).decode("utf-8"))
        assert meta == {
            "app_key": "demo",
            "name": "demo 应用",
            "version": "1.0.0",
            "category": "工具",
            "description": "演示",
            "entry": "bin/app.exe",
        }
        assert hashlib.sha256(req["body"]).hexdigest() == result["digest"]
        with zipfile.ZipFile(io.BytesIO(req["body"])) as archive:
            assert sorted(archive.namelist()) == ["README.txt", "bin/app.exe"]
        assert result["source_id"] == "src-native"
        assert result["protocol"] == "native"


def test_push_native_encodes_unicode_source_path(env):
    service, store, paths, credentials, _, root = env
    credentials.set("write-ref", "secret-token")
    with fake_http_server() as (url, captured):
        insert_source(
            store,
            "src-unicode",
            f"{url}/仓库",
            protocol="native",
            write_token_ref="write-ref",
        )
        result = service.push("inst-demo", "src-unicode")
        assert result["source_id"] == "src-unicode"
        assert captured[0]["path"] == "/%E4%BB%93%E5%BA%93/v1/uploads"
        assert captured[0]["headers"]["authorization"] == "Bearer secret-token"


def test_push_native_cross_origin_redirect_strips_write_credentials(env):
    service, store, paths, credentials, _, root = env
    credentials.set("write-ref", "secret-token")
    target_hits: list[dict[str, str]] = []

    class TargetHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_GET(self):  # noqa: N802
            target_hits.append({key.lower(): value for key, value in self.headers.items()})
            body = b'{"ok": true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    target = ThreadingHTTPServer(("127.0.0.1", 0), TargetHandler)
    target_thread = threading.Thread(target=target.serve_forever, daemon=True)
    target_thread.start()
    target_url = f"http://127.0.0.1:{target.server_address[1]}/v1/uploads"

    class RedirectHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            self.send_response(302)
            self.send_header("Location", target_url)
            self.send_header("Content-Length", "0")
            self.end_headers()

    redirect = ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
    redirect_thread = threading.Thread(target=redirect.serve_forever, daemon=True)
    redirect_thread.start()
    try:
        source_url = f"http://127.0.0.1:{redirect.server_address[1]}"
        insert_source(
            store,
            "src-redirect",
            source_url,
            protocol="native",
            write_token_ref="write-ref",
        )
        service.push("inst-demo", "src-redirect")
        assert target_hits, "跨源跳转后的目标服务器应收到请求"
        assert "authorization" not in target_hits[0]
        assert "x-app-meta" not in target_hits[0]
    finally:
        redirect.shutdown()
        redirect.server_close()
        redirect_thread.join(timeout=2)
        target.shutdown()
        target.server_close()
        target_thread.join(timeout=2)


def test_push_native_requires_write_token_and_maps_http_error(env):
    service, store, paths, credentials, _, root = env
    with fake_http_server(status=409, body=b'{"ok": false}') as (url, _captured):
        insert_source(store, "src-no-token", url, protocol="native", write_token_ref="")
        with pytest.raises(AppError) as info:
            service.push("inst-demo", "src-no-token")
        assert info.value.code == CODE_REPO_AUTH

        credentials.set("w2", "tok")
        insert_source(store, "src-conflict", url, protocol="native", write_token_ref="w2")
        with pytest.raises(AppError) as info:
            service.push("inst-demo", "src-conflict")
        assert info.value.code == CODE_PUBLISH_FAILED
        assert "409" in info.value.message


def test_push_appbox_preconditions_and_unsupported_endpoint(env):
    service, store, paths, credentials, _, root = env
    with fake_http_server() as (url, captured):
        insert_source(
            store, "src-public", url, protocol="appbox", is_public=1, write_token_ref="w"
        )
        credentials.set("w", "tok")
        with pytest.raises(AppError) as info:
            service.push("inst-demo", "src-public")
        assert info.value.code == CODE_PUBLISH_FAILED
        assert captured == []

        insert_source(store, "src-no-write", url, protocol="appbox", write_token_ref="")
        with pytest.raises(AppError) as info:
            service.push("inst-demo", "src-no-write")
        assert info.value.code == CODE_PUBLISH_FAILED

    with fake_http_server(respond_404=True) as (url, captured):
        insert_source(
            store, "src-404", url, protocol="appbox", write_token_ref="w"
        )
        with pytest.raises(AppError) as info:
            service.push("inst-demo", "src-404")
        assert info.value.code == CODE_PUBLISH_FAILED
        assert "/uploadfile" in info.value.message
        assert captured[0]["path"] == "/uploadfile"
        assert "token" not in captured[0]["path"]


def test_push_appbox_success_keeps_token_out_of_url(env):
    service, store, paths, credentials, _, root = env
    credentials.set("w", "tok-old")
    with fake_http_server(body=b"ok") as (url, captured):
        insert_source(store, "src-old", url, protocol="appbox", write_token_ref="w")
        result = service.push("inst-demo", "src-old")
        req = captured[0]
        assert req["path"] == "/uploadfile"
        assert "?" not in req["path"]
        assert "tok-old" not in req["path"]
        assert req["headers"]["authorization"] == "Bearer tok-old"
        assert b"tok-old" in req["body"]
        assert result["protocol"] == "appbox"
        assert result["source_id"] == "src-old"


@pytest.mark.skipif(os.name == "nt", reason="POSIX 执行位在 Windows 上无法直接验证")
def test_build_archive_preserves_unix_executable_bit(tmp_path):
    source = tmp_path / "pkg" / "start.sh"
    source.parent.mkdir(parents=True)
    source.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    source.chmod(0o777)  # 组/其他写位应被清掉，执行位要保留

    archive = package_io.build_archive(tmp_path / "pkg", ["start.sh"], tmp_path / "out")

    with zipfile.ZipFile(archive["path"]) as bundle:
        info = bundle.getinfo("start.sh")
    mode = (info.external_attr >> 16) & 0o777
    assert mode & stat.S_IXUSR
    assert not mode & stat.S_IWGRP
    assert not mode & stat.S_IWOTH


def test_share_config_text_uses_public_url(env):
    service, store, *_ = env
    updated = service.update_settings(
        {
            "enabled": True,
            "bind_host": "127.0.0.1",
            "bind_port": 0,
            "public_url": "http://192.0.2.5:7575/",
        }
    )
    assert updated["settings"]["public_url"] == "http://192.0.2.5:7575"
    created = service.create_share(permission="read")
    cfg = json.loads(created["config_text"])
    assert cfg["url"] == "http://192.0.2.5:7575"
    assert cfg["sources"][0]["url"] == "http://192.0.2.5:7575"

    overridden = service.create_share(permission="read", public_url="https://hub.example:9999")
    assert json.loads(overridden["config_text"])["url"] == "https://hub.example:9999"
    service.stop()
def test_create_share_rejects_bad_public_url_without_leaving_record(env):
    from apphub.application.shared.errors import CODE_BAD_REQUEST, AppError

    service, store, *_ = env
    before = len(store.query("SELECT * FROM shares"))
    with pytest.raises(AppError) as info:
        service.create_share(permission="read", public_url="ftp://bad")
    assert info.value.code == CODE_BAD_REQUEST
    assert len(store.query("SELECT * FROM shares")) == before, "校验失败不能留下孤儿分享记录"


def test_create_share_falls_back_to_local_ip_when_bound_all(env, monkeypatch):
    from apphub_apps_lib.publishing import usecase as publishing_usecase

    service, store, *_ = env
    service.update_settings({"enabled": False, "bind_host": "0.0.0.0", "bind_port": 7575, "public_url": ""})
    monkeypatch.setattr(publishing_usecase, "_local_ip", lambda: "192.0.2.55")
    created = service.create_share(permission="read")
    cfg = json.loads(created["config_text"])
    assert cfg["url"] == "http://192.0.2.55:7575"
    assert cfg["sources"][0]["url"] == "http://192.0.2.55:7575"
