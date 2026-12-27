"""P3/P4 HTTP 路由：apps / repositories / transfers 的注册与 envelope 映射。"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from apphub.plugin_sdk import AppError, envelope
from apphub_apps_lib.http import (
    build_apps_router,
    build_repositories_router,
    build_transfers_router,
)
from apphub_apps_lib.deployments.usecase import DeploymentService
from apphub_apps_lib.apps.usecase import AppService
from apphub_apps_lib.repositories.usecase import RepositoryService
from apphub_apps_lib.transfers.usecase import TransferService
from apphub_apps_lib.outbound.app_paths import AppPaths
from apphub_apps_lib.outbound.credentials import Credentials
from apphub_apps_lib.outbound.sqlite_catalog.store import SqliteStore
from apphub_apps_lib.outbound.sqlite_catalog.transfer_store import TransferStore


def make_env(tmp_path: Path):
    store = SqliteStore(tmp_path / "apphub.sqlite3")
    credentials = Credentials(tmp_path / "config" / "credentials.json")
    paths = AppPaths(tmp_path / "data")
    apps = AppService(store, paths)
    repositories = RepositoryService(store, credentials, paths)
    transfers = TransferService(store, paths, apps, repositories)
    deployments = DeploymentService(store, paths, reload_config=lambda: None)
    app = FastAPI()

    @app.exception_handler(AppError)
    async def on_app_error(_request, exc: AppError):
        return JSONResponse(envelope(exc.code, exc.message))

    app.include_router(
        build_apps_router(apps, paths, deployments), prefix="/api/apps"
    )
    app.include_router(build_repositories_router(repositories), prefix="/api/repositories")
    app.include_router(build_transfers_router(transfers), prefix="/api/transfers")
    return TestClient(app), apps, repositories, transfers, paths


def enable_source(repositories: RepositoryService) -> None:
    repositories.update_settings(
        {
            "sources": [
                {
                    "id": "src",
                    "name": "测试源",
                    "url": "http://127.0.0.1:9/ws",
                    "protocol": "appbox",
                    "token": "tok",
                }
            ]
        }
    )


def zip_bytes(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def test_apps_routes_import_list_patch_activate_open(tmp_path, monkeypatch):
    client, _, _, _, _ = make_env(tmp_path)
    source = tmp_path / "Demo.exe"
    source.write_bytes(b"exe")
    imported = client.post(
        "/api/apps/import",
        json={
            "path": str(source),
            "kind": "copy",
            "name": "Demo",
            "version": "1.0",
            "args": ["--hello"],
        },
    ).json()
    assert imported["code"] == 0
    app_id = imported["data"]["app"]["id"]
    install_id = imported["data"]["install"]["id"]

    listed = client.get("/api/apps").json()
    assert listed["code"] == 0
    assert listed["data"]["apps"][0]["id"] == app_id
    assert listed["data"]["categories"] == []

    got = client.get(f"/api/apps/{app_id}").json()
    assert got["data"]["active_install_id"] == install_id

    patched = client.patch(f"/api/apps/{app_id}", json={"category": "工具"}).json()
    assert patched["code"] == 0
    assert patched["data"]["category"] == "工具"

    activated = client.post(
        f"/api/apps/{app_id}/versions/{install_id}/activate"
    ).json()
    assert activated["code"] == 0
    assert activated["data"]["active_install_id"] == install_id

    launched: list = []
    monkeypatch.setattr(
        "subprocess.Popen",
        lambda argv, cwd=None, **kwargs: launched.append((argv, cwd)),
    )
    opened = client.post(f"/api/apps/{app_id}/open", json={}).json()
    assert opened["code"] == 0
    assert opened["data"]["opened"] is True
    assert opened["data"]["method"] == "process"
    assert launched and launched[0][0][0].endswith("Demo.exe")

    folder_launches: list = []
    monkeypatch.setattr("apphub_apps_lib.apps.usecase._is_windows", lambda: True)
    monkeypatch.setattr(
        "subprocess.Popen",
        lambda argv, cwd=None, **kwargs: folder_launches.append(list(argv)),
    )
    package_open = client.post(
        f"/api/apps/{app_id}/open",
        json={"install_id": install_id, "target": "package_dir"},
    ).json()
    assert package_open["code"] == 0
    assert package_open["data"]["method"] == "folder"
    assert folder_launches and folder_launches[-1][0] == "explorer"

    copied = client.post(
        f"/api/apps/{app_id}/copy-package",
        json={"install_id": install_id, "dest_dir": str(tmp_path / "copied")},
    ).json()
    assert copied["code"] == 0
    assert copied["data"]["copied"] is True
    assert Path(copied["data"]["path"]).is_file()

    missing = client.get("/api/apps/no-such").json()
    assert missing["code"] == 6015

    invalid = client.post(
        "/api/apps/import", json={"path": str(tmp_path / "nope.exe")}
    ).json()
    assert invalid["code"] == 6016


def test_apps_upload_route_accepts_multipart(tmp_path):
    client, _, _, _, paths = make_env(tmp_path)
    boundary = "----apphubtest"
    filename = "测试文件.txt"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        "Content-Type: text/plain\r\n\r\n"
        "hello-upload\r\n"
        f"--{boundary}--\r\n"
    ).encode("utf-8")
    response = client.post(
        "/api/apps/upload",
        content=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    ).json()
    assert response["code"] == 0
    data = response["data"]
    assert data["filename"] == filename
    assert data["size"] == len("hello-upload".encode("utf-8"))
    target = Path(data["path"])
    assert paths.uploads.resolve() in target.resolve().parents
    assert target.read_bytes() == b"hello-upload"


def test_apps_import_appbox_routes_preview_and_confirm(tmp_path):
    client, _, _, _, _ = make_env(tmp_path)
    workspace = tmp_path / "AppBoxData"
    (workspace / "Demo" / "1.0").mkdir(parents=True)
    (workspace / "Demo" / "1.0" / "demo.exe").write_bytes(b"exe")
    (workspace / "ConfigAppList.yml").write_text(
        """\
AppList:
  - Name: Demo
    Uri: Demo
    Version: "1.0"
    InitFile: demo.exe
    AppItemTypeCode: 0
""",
        encoding="utf-8",
    )
    box_dir = tmp_path / "box"
    box_dir.mkdir()
    config_file = box_dir / "ConfigAppBox.yml"
    config_file.write_text(
        "ConfigWorkSpaceDir:\n  LocalURIs:\n    - ../AppBoxData\n  RemoteURIs: []\n",
        encoding="utf-8",
    )
    preview = client.post(
        "/api/apps/import-appbox/preview", json={"config_path": str(config_file)}
    ).json()
    assert preview["code"] == 0
    assert preview["data"]["found"] is True
    assert len(preview["data"]["items"]) == 1

    no_confirm = client.post(
        "/api/apps/import-appbox",
        json={"config_path": str(config_file), "confirm": False},
    ).json()
    assert no_confirm["code"] == 6010

    imported = client.post(
        "/api/apps/import-appbox",
        json={"config_path": str(config_file), "confirm": True},
    ).json()
    assert imported["code"] == 0
    assert len(imported["data"]["imported"]) == 1
    assert client.get("/api/apps").json()["data"]["apps"][0]["id"] == "demo"


def test_repositories_routes_settings_lock_and_config(tmp_path):
    client, _, repositories, _, _ = make_env(tmp_path)
    settings = client.get("/api/repositories/settings").json()
    assert settings["code"] == 0
    assert settings["data"]["unlocked"] is False

    locked = client.get("/api/repositories").json()
    assert locked["code"] == 6017

    put = client.put(
        "/api/repositories/settings",
        json={
            "sources": [
                {
                    "id": "src",
                    "name": "测试源",
                    "url": "http://127.0.0.1:9/ws",
                    "protocol": "appbox",
                    "token": "secret-9999",
                }
            ]
        },
    ).json()
    assert put["code"] == 0
    assert put["data"]["unlocked"] is True
    assert put["data"]["sources"][0]["token_mask"] == "****9999"

    catalog = client.get("/api/repositories").json()
    assert catalog["code"] == 0
    assert catalog["data"]["total"] == 0

    exported = client.post("/api/repositories/config/export", json={}).json()
    assert exported["code"] == 0
    assert "secret-9999" not in exported["data"]["text"]

    preview = client.post(
        "/api/repositories/config/preview",
        json={
            "text": (
                '{"format":"apphub-config-v1","sources":['
                '{"id":"new","name":"新源","url":"http://127.0.0.1:8","protocol":"appbox"}'
                "]}"
            )
        },
    ).json()
    assert preview["code"] == 0
    assert preview["data"]["added"] == ["new"]
    assert preview["data"]["removed"] == ["src"]

    invalid = client.post(
        "/api/repositories/config/import",
        json={"text": "not-json", "confirm": True},
    ).json()
    assert invalid["code"] == 6023
    # 非法导入不改变原配置
    assert client.get("/api/repositories/settings").json()["data"]["unlocked"] is True

    imported = client.post(
        "/api/repositories/config/import",
        json={
            "text": (
                '{"format":"apphub-config-v1","sources":['
                '{"id":"new","name":"新源","url":"http://127.0.0.1:8","protocol":"appbox","token":"t"}'
                "]}"
            ),
            "confirm": True,
        },
    ).json()
    assert imported["code"] == 0
    assert [item["id"] for item in imported["data"]["sources"]] == ["new"]
    restored = client.post("/api/repositories/config/restore").json()
    assert restored["code"] == 0
    assert [item["id"] for item in restored["data"]["sources"]] == ["src"]


def test_transfers_routes_download_list_and_state_errors(tmp_path):
    client, _, repositories, transfers, _ = make_env(tmp_path)
    locked = client.get("/api/transfers").json()
    assert locked["code"] == 6017

    repositories.update_settings(
        {
            "token": "tok",
            "sources": [
                {"id": "src", "name": "本地源", "url": str(tmp_path), "protocol": "appbox", "enabled": True, "is_public": True}
            ],
        }
    )
    empty = client.get("/api/transfers").json()
    assert empty["code"] == 0
    assert empty["data"]["tasks"] == []

    local_zip = tmp_path / "demo_1.0.zip"
    local_zip.write_bytes(zip_bytes({"demo.exe": b"exe"}))
    started = client.post(
        "/api/transfers/download",
        json={
            "source_id": "src",
            "app_key": "demo",
            "version": "1.0",
        },
    ).json()
    assert started["code"] == 0
    task_id = started["data"]["id"]
    assert transfers.wait_idle(8.0)

    listed = client.get("/api/transfers").json()
    assert listed["code"] == 0
    task = next(item for item in listed["data"]["tasks"] if item["id"] == task_id)
    assert task["state"] == "completed"
    assert task["install_id"]

    pause_done = client.post(f"/api/transfers/{task_id}/pause").json()
    assert pause_done["code"] == 6018
    cancel_done = client.post(f"/api/transfers/{task_id}/cancel").json()
    assert cancel_done["code"] == 6018
    missing = client.post("/api/transfers/no-such/cleanup").json()
    assert missing["code"] == 6001

    bad = client.post(
        "/api/transfers/download", json={"source_id": "src", "app_key": "", "version": ""}
    ).json()
    assert bad["code"] == 6010


def test_transfers_clear_route_returns_removed_and_guards_empty_ids(tmp_path):
    client, apps, repositories, transfers, _ = make_env(tmp_path)
    repositories.update_settings(
        {
            "token": "tok",
            "sources": [
                {
                    "id": "src",
                    "name": "本地源",
                    "url": str(tmp_path),
                    "protocol": "appbox",
                    "enabled": True,
                    "is_public": True,
                }
            ],
        }
    )
    local_zip = tmp_path / "demo_1.0.zip"
    local_zip.write_bytes(zip_bytes({"demo.exe": b"exe"}))
    started = client.post(
        "/api/transfers/download",
        json={"source_id": "src", "app_key": "demo", "version": "1.0"},
    ).json()
    assert started["code"] == 0
    done_id = started["data"]["id"]
    assert transfers.wait_idle(8.0)

    # 缺失/空 ids 绝不能误删全部
    for body in ({}, {"ids": []}, {"ids": None}):
        resp = client.post("/api/transfers/clear", json=body).json()
        assert resp["code"] == 0
        assert resp["data"] == {"removed": 0}
    assert len(client.get("/api/transfers").json()["data"]["tasks"]) == 1
    no_body = client.post("/api/transfers/clear")
    assert no_body.status_code == 200
    assert no_body.json()["data"] == {"removed": 0}

    store = transfers._store
    rows = TransferStore(store)
    for task_id, state, cleanup, error in (
        ("cancel-ok", "canceled", [], ""),
        ("cancel-pending", "canceled", [str(tmp_path / "left.part")], ""),
        ("cancel-err", "canceled", [], "清理未完成：1 项待重试"),
        ("failed-1", "failed", [str(tmp_path / "failed.bin")], "下载失败"),
        ("paused-1", "paused", [], ""),
        ("queued-1", "queued", [], ""),
    ):
        rows.insert(
            {
                "id": task_id,
                "source_id": "src",
                "app_key": "demo",
                "version": "1.0",
                "state": state,
                "cleanup_paths": cleanup,
                "error": error,
            }
        )

    cleared = client.post(
        "/api/transfers/clear",
        json={
            "ids": [
                done_id,
                "cancel-ok",
                "cancel-pending",
                "cancel-err",
                "failed-1",
                "paused-1",
                "queued-1",
                "missing",
            ]
        },
    ).json()
    assert cleared["code"] == 0
    assert cleared["data"] == {"removed": 2}

    pending = {item["id"]: item for item in client.get("/api/transfers").json()["data"]["tasks"]}
    assert pending["cancel-pending"]["cleanup_pending"] is True and not pending["cancel-pending"]["error"]
    assert pending["cancel-err"]["cleanup_pending"] is True
    left = set(pending)
    assert left == {"cancel-pending", "cancel-err", "failed-1", "paused-1", "queued-1"}
    # 清历史后应用安装记录仍在
    listed_apps = apps.list_apps()["apps"]
    demo = next(item for item in listed_apps if item["id"] == AppService.catalog_app_id("src", "demo"))
    assert demo["installs"]


def test_upload_rejects_oversized_body(tmp_path):
    client, apps, *_ = make_env(tmp_path)
    apps.max_upload_bytes = 16
    big = client.post(
        "/api/apps/upload",
        content=b"x" * 100,
        headers={"content-type": "application/octet-stream", "x-filename": "big.bin"},
    ).json()
    assert big["code"] == 6016
    assert client.get("/api/apps").json()["data"]["apps"] == []

    ok = client.post(
        "/api/apps/upload",
        content=b"ok",
        headers={"content-type": "application/octet-stream", "x-filename": "small.bin"},
    ).json()
    assert ok["code"] == 0
    assert ok["data"]["size"] == 2


def test_public_repo_manual_item_http(tmp_path):
    client, _, _, _, _ = make_env(tmp_path)
    source = {"id": "pub", "url": "https://repo.test/测试", "is_public": True}
    assert client.put("/api/repositories/settings", json={"sources": [source]}).json()["data"]["unlocked"]
    body = {"source_id": "pub", "app_key": "工具", "version": "1"}
    path = "/api/repositories/items"
    assert client.post(path, json={**body, "download_url": "https://repo.test/工具.zip"}).json()["code"] == 0
    assert client.get("/api/repositories").json()["data"]["items"][0]["manual"]
    assert client.post(path + "/remove", json=body).json()["data"]["removed"]
    assert client.get("/api/repositories").json()["data"]["total"] == 0
