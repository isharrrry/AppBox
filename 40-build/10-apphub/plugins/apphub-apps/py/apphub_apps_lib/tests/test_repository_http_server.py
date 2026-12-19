"""资源服务 listen 集成测试：真实 127.0.0.1 随机端口 + 标准库 HTTP 客户端。"""

from __future__ import annotations

import base64
import hashlib
import http.client
import io
import json
import zipfile

import pytest

from apphub_apps_lib.outbound.app_paths import AppPaths
from apphub_apps_lib.outbound.credentials import Credentials
from apphub_apps_lib.outbound.sqlite_catalog.store import SqliteStore
from apphub_apps_lib.publishing.usecase import PublishingService


def make_zip(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def http_request(port, method, path, *, headers=None, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        resp_headers = {key.lower(): value for key, value in resp.getheaders()}
        return resp.status, resp_headers, data
    finally:
        conn.close()


def auth(token: str, extra: dict | None = None) -> dict:
    headers = {"Authorization": f"Bearer {token}"}
    headers.update(extra or {})
    return headers


def meta_header(meta: dict) -> str:
    return base64.b64encode(json.dumps(meta, ensure_ascii=False).encode("utf-8")).decode("ascii")


@pytest.fixture()
def server_env(tmp_path):
    store = SqliteStore(tmp_path / "apphub.sqlite3")
    paths = AppPaths(tmp_path / "data")
    credentials = Credentials(tmp_path / "credentials.json")
    app_root = tmp_path / "apps" / "demo"
    (app_root / "bin").mkdir(parents=True)
    (app_root / "bin" / "app.exe").write_bytes(b"EXE-CONTENT-1234567890")
    (app_root / "README.txt").write_text("readme", encoding="utf-8")
    store.execute(
        """
        INSERT INTO installs
            (id, app_id, version, name, kind, install_path, entry, category,
             description, manifest_json, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "inst-demo",
            "demo",
            "1.0.0",
            "Demo",
            "managed",
            str(app_root),
            "bin/app.exe",
            "工具",
            "演示",
            "",
            1.0,
            1.0,
        ),
    )
    service = PublishingService(store, paths, credentials)
    item = service.create_snapshot("inst-demo")
    service.update_settings(
        {"enabled": True, "bind_host": "127.0.0.1", "bind_port": 0, "allow_upload": True}
    )
    port = service.server_state()["port"]
    read_token = json.loads(service.create_share(permission="read")["config_text"])["token"]
    write_token = json.loads(service.create_share(permission="write")["config_text"])["token"]
    scoped_token = json.loads(
        service.create_share(permission="read", scopes=["other"])["config_text"]
    )["token"]
    yield {
        "service": service,
        "store": store,
        "paths": paths,
        "credentials": credentials,
        "port": port,
        "item": item,
        "read_token": read_token,
        "write_token": write_token,
        "scoped_token": scoped_token,
        "root": app_root,
    }
    service.stop()


def test_health_needs_no_auth(server_env):
    status, headers, body = http_request(server_env["port"], "GET", "/v1/health")
    assert status == 200
    assert headers["content-type"].startswith("application/json")
    assert json.loads(body) == {"ok": True, "service": "apphub"}


def test_catalog_requires_auth_and_respects_scopes_and_deleted(server_env):
    port = server_env["port"]
    status, _, _ = http_request(port, "GET", "/v1/catalog")
    assert status == 401
    status, _, _ = http_request(port, "GET", "/v1/catalog", headers=auth("wrong"))
    assert status == 401

    status, _, body = http_request(
        port, "GET", "/v1/catalog?page=1&page_size=10", headers=auth(server_env["read_token"])
    )
    assert status == 200
    payload = json.loads(body)
    assert payload["total"] == 1
    item = payload["items"][0]
    assert item["app_key"] == "demo"
    assert item["version"] == "1.0.0"
    assert item["digest"] == server_env["item"]["digest"]
    assert item["download_url"] == f"/v1/packages/{item['digest']}"

    status, _, body = http_request(
        port, "GET", "/v1/catalog", headers=auth(server_env["scoped_token"])
    )
    assert status == 200
    assert json.loads(body)["total"] == 0
    assert json.loads(body)["items"] == []

    # 分页参数非法 → 400
    status, _, _ = http_request(
        port, "GET", "/v1/catalog?page=x", headers=auth(server_env["read_token"])
    )
    assert status == 400


def test_package_full_and_range_download(server_env):
    port = server_env["port"]
    digest = server_env["item"]["digest"]
    path = f"/v1/packages/{digest}"
    expected = (server_env["paths"].published / f"{digest}.zip").read_bytes()
    total = len(expected)

    status, _, _ = http_request(port, "GET", path)
    assert status == 401

    status, headers, body = http_request(
        port, "GET", path, headers=auth(server_env["read_token"])
    )
    assert status == 200
    assert headers["accept-ranges"] == "bytes"
    assert int(headers["content-length"]) == total
    assert headers["content-type"] == "application/zip"
    assert body == expected

    # 206 闭区间
    status, headers, body = http_request(
        port, "GET", path, headers=auth(server_env["read_token"], {"Range": "bytes=0-9"})
    )
    assert status == 206
    assert headers["content-range"] == f"bytes 0-9/{total}"
    assert int(headers["content-length"]) == 10
    assert body == expected[:10]

    # 206 开区间
    status, headers, body = http_request(
        port, "GET", path, headers=auth(server_env["read_token"], {"Range": "bytes=10-"})
    )
    assert status == 206
    assert headers["content-range"] == f"bytes 10-{total - 1}/{total}"
    assert body == expected[10:]

    # 后缀范围
    status, headers, body = http_request(
        port, "GET", path, headers=auth(server_env["read_token"], {"Range": "bytes=-5"})
    )
    assert status == 206
    assert body == expected[-5:]

    # 越界 → 416
    status, headers, body = http_request(
        port,
        "GET",
        path,
        headers=auth(server_env["read_token"], {"Range": f"bytes={total + 10}-"}),
    )
    assert status == 416
    assert headers["content-range"] == f"bytes */{total}"

    # 下架后 404
    server_env["service"].delete_item(server_env["item"]["id"])
    status, _, _ = http_request(port, "GET", path, headers=auth(server_env["read_token"]))
    assert status == 404


def test_package_scope_and_revocation_enforced(server_env):
    port = server_env["port"]
    digest = server_env["item"]["digest"]
    status, _, _ = http_request(
        port, "GET", f"/v1/packages/{digest}", headers=auth(server_env["scoped_token"])
    )
    assert status == 403

    # 撤销后立即 401
    shares = server_env["service"].status()["shares"]
    read_share = next(item for item in shares if item["permission"] == "read" and not item["scopes"])
    server_env["service"].revoke_share(read_share["id"])
    status, _, _ = http_request(
        port, "GET", "/v1/catalog", headers=auth(server_env["read_token"])
    )
    assert status == 401


def test_upload_via_http_requires_write_and_allow_upload(server_env):
    port = server_env["port"]
    zip_payload = make_zip({"app.exe": b"uploaded", "apphub.yaml": b"schemaVersion: 1"})
    meta = {"app_key": "pushed", "name": "Pushed", "version": "2.0.0"}
    upload_headers = {
        "Content-Type": "application/zip",
        "X-App-Meta": meta_header(meta),
    }

    # 只读令牌 → 403
    status, _, _ = http_request(
        port,
        "POST",
        "/v1/uploads",
        headers=auth(server_env["read_token"], upload_headers),
        body=zip_payload,
    )
    assert status == 403

    # 写令牌成功
    status, _, body = http_request(
        port,
        "POST",
        "/v1/uploads",
        headers=auth(server_env["write_token"], upload_headers),
        body=zip_payload,
    )
    assert status == 200
    result = json.loads(body)
    assert result["digest"] == hashlib.sha256(zip_payload).hexdigest()
    assert result["app_key"] == "pushed"
    assert result["version"] == "2.0.0"
    assert (server_env["paths"].published / f"{result['digest']}.zip").read_bytes() == zip_payload

    # 同版本不同内容 → 409
    other_zip = make_zip({"app.exe": b"different"})
    status, _, body = http_request(
        port,
        "POST",
        "/v1/uploads",
        headers=auth(server_env["write_token"], upload_headers),
        body=other_zip,
    )
    assert status == 409
    assert json.loads(body)["code"] == "conflict"

    # 缺 X-App-Meta → 400；坏 zip → 400
    status, _, _ = http_request(
        port,
        "POST",
        "/v1/uploads",
        headers=auth(server_env["write_token"], {"Content-Type": "application/zip"}),
        body=zip_payload,
    )
    assert status == 400
    status, _, _ = http_request(
        port,
        "POST",
        "/v1/uploads",
        headers=auth(server_env["write_token"], upload_headers),
        body=b"not-a-zip",
    )
    assert status == 400

    # 上传后出现在目录里
    status, _, body = http_request(
        port, "GET", "/v1/catalog", headers=auth(server_env["read_token"])
    )
    assert status == 200
    keys = {(item["app_key"], item["version"]) for item in json.loads(body)["items"]}
    assert ("pushed", "2.0.0") in keys

    # 关闭接收上传 → 403
    server_env["service"].update_settings({"allow_upload": False})
    zip2 = make_zip({"x.txt": b"x"})
    status, _, body = http_request(
        port,
        "POST",
        "/v1/uploads",
        headers=auth(
            server_env["write_token"],
            {"Content-Type": "application/zip", "X-App-Meta": meta_header({**meta, "version": "3.0.0"})},
        ),
        body=zip2,
    )
    assert status == 403
    assert json.loads(body)["code"] == "upload_disabled"


def test_server_stop_releases_port_and_unknown_path_404(server_env):
    port = server_env["port"]
    status, _, _ = http_request(port, "GET", "/v1/unknown")
    assert status == 404

    server_env["service"].stop()
    with pytest.raises(OSError):
        http_request(port, "GET", "/v1/health")
