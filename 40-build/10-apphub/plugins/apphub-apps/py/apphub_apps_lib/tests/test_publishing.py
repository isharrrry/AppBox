"""发布控制台路由：envelope、设置、快照、分享与推送错误码。"""

from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from apphub.plugin_sdk import AppError, envelope
from apphub_apps_lib.http import build_publishing_router
from apphub_apps_lib.outbound.app_paths import AppPaths
from apphub_apps_lib.outbound.credentials import Credentials
from apphub_apps_lib.outbound.sqlite_catalog.store import SqliteStore
from apphub_apps_lib.publishing.usecase import PublishingService
from apphub.application.shared.errors import CODE_APP_NOT_FOUND, CODE_NOT_FOUND


@pytest.fixture()
def stack(tmp_path):
    store = SqliteStore(tmp_path / "data" / "apphub.sqlite3")
    paths = AppPaths(tmp_path / "data")
    credentials = Credentials(tmp_path / "config" / "credentials.json")
    app_root = tmp_path / "apps" / "demo"
    (app_root / "bin").mkdir(parents=True)
    (app_root / "bin" / "app.exe").write_bytes(b"exe")
    store.execute(
        """
        INSERT INTO installs
            (id, app_id, version, name, kind, install_path, entry, category,
             description, manifest_json, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "inst-1",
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
    app = FastAPI()

    @app.exception_handler(AppError)
    async def on_app_error(_request, exc: AppError):
        return JSONResponse(envelope(exc.code, exc.message))

    app.include_router(build_publishing_router(service), prefix="/api/publishing")
    return TestClient(app), service, stack_store(store), paths


def stack_store(store: SqliteStore) -> SqliteStore:
    return store


def test_get_publishing_returns_contract_shape(stack):
    client, *_ = stack
    body = client.get("/api/publishing").json()
    assert body["code"] == 0
    data = body["data"]
    assert set(data) == {"settings", "server", "items", "shares"}
    assert data["settings"] == {
        "enabled": False,
        "bind_host": "0.0.0.0",
        "bind_port": 7500,
        "allow_upload": False,
        "public_url": "",
    }
    assert data["server"]["running"] is False
    assert data["items"] == []
    assert data["shares"] == []


def test_publishing_routes_item_share_and_settings(stack):
    client, service, store, paths = stack
    created = client.post(
        "/api/publishing/items", json={"install_id": "inst-1"}
    ).json()
    assert created["code"] == 0
    item = created["data"]
    assert item["digest"]
    assert item["version"] == "1.0.0"

    share_resp = client.post(
        "/api/publishing/shares",
        json={"label": "同事", "permission": "read", "scopes": ["demo"], "expires_in_s": 60},
    ).json()
    assert share_resp["code"] == 0
    share_data = share_resp["data"]
    assert "config_text" in share_data
    assert "token_hash" not in share_data["share"]
    config = json.loads(share_data["config_text"])
    assert config["permission"] == "read"
    assert config["token"]

    status = client.get("/api/publishing").json()["data"]
    assert len(status["items"]) == 1
    assert len(status["shares"]) == 1
    assert config["token"] not in json.dumps(status, ensure_ascii=False)

    revoked = client.delete(f"/api/publishing/shares/{share_data['share']['id']}").json()
    assert revoked["code"] == 0
    assert revoked["data"]["revoked_at"] is not None

    deleted = client.delete(f"/api/publishing/items/{item['id']}").json()
    assert deleted["code"] == 0
    assert deleted["data"]["visible"] is False
    assert not (paths.published / f"{item['digest']}.zip").exists()

    settings = client.put(
        "/api/publishing/settings",
        json={"enabled": True, "bind_host": "127.0.0.1", "bind_port": 0, "allow_upload": True},
    ).json()
    assert settings["code"] == 0
    assert settings["data"]["server"]["running"] is True
    assert settings["data"]["settings"]["allow_upload"] is True
    service.stop()


def test_publishing_errors_use_envelope_codes(stack):
    client, *_ = stack
    bad_item = client.post("/api/publishing/items", json={"install_id": "nope"}).json()
    assert bad_item["code"] == CODE_APP_NOT_FOUND

    bad_push = client.post(
        "/api/publishing/push", json={"install_id": "inst-1", "source_id": "missing"}
    ).json()
    assert bad_push["code"] == CODE_NOT_FOUND
