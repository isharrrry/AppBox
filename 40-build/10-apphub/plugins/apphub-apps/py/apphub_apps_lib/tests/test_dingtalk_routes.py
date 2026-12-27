"""钉盘授权与仓库源 HTTP 路由（/api/repositories/dingtalk/*）。"""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from apphub.plugin_sdk import AppError, envelope
from apphub_apps_lib.http import build_repositories_router
from apphub_apps_lib.outbound.app_paths import AppPaths
from apphub_apps_lib.outbound.credentials import Credentials
from apphub_apps_lib.outbound.sqlite_catalog.store import SqliteStore
from apphub_apps_lib.repositories.usecase import RepositoryService


class FakeDingTalk:
    def __init__(self) -> None:
        self.accounts = {
            "dd-1": {
                "id": "dd-1",
                "corp_id": "c1",
                "corp_name": "测试公司",
                "user_id": "u1",
                "user_name": "张三",
                "status": "active",
                "last_error": "",
                "created_at": 1.0,
                "updated_at": 1.0,
            }
        }
        self.folder_calls: list[dict] = []
        self.settings_value = {
            "dws_path": "",
            "dws_available": True,
            "dws_resolved_path": "fake-dws",
            "dws_error": "",
        }

    def settings(self) -> dict:
        return dict(self.settings_value)

    def update_settings(self, payload: dict) -> dict:
        if payload.get("dws_path"):
            self.settings_value["dws_path"] = payload["dws_path"]
        return self.settings()

    def list_accounts(self, check: bool = True) -> list[dict]:
        return [dict(item) for item in self.accounts.values()]

    def get_account_meta(self, account_id: str) -> dict:
        if account_id not in self.accounts:
            raise AppError(6001, f"钉钉授权不存在：{account_id}", field="account_id")
        return dict(self.accounts[account_id])

    def start_login(self, *, target_account_id: str = "") -> dict:
        return {
            "session_id": "sess-1",
            "status": "pending",
            "auth_url": "https://login.dingtalk.com/oauth2/auth?client_id=x",
            "error": "",
            "account_id": "",
        }

    def login_status(self, session_id: str) -> dict:
        if session_id != "sess-1":
            raise AppError(6001, "钉钉授权会话不存在或已结束", field="session_id")
        return {
            "session_id": session_id,
            "status": "success",
            "auth_url": "",
            "error": "",
            "account_id": "dd-1",
            "account": dict(self.accounts["dd-1"]),
        }

    def cancel_login(self, session_id: str) -> dict:
        return {"session_id": session_id, "status": "canceled", "auth_url": "", "error": "", "account_id": ""}

    def list_spaces(self, account_id: str) -> dict:
        self.get_account_meta(account_id)
        return {
            "account_id": account_id,
            "spaces": [
                {
                    "space_id": "s1",
                    "space_name": "示例软件空间",
                    "space_type": "orgSpace",
                    "root_folder_id": "root-1",
                    "readable": True,
                    "error": "",
                }
            ],
            "warnings": [],
        }

    def list_folders(
        self,
        account_id: str,
        folder_id: str,
        *,
        space_id: str = "",
        space_type: str = "",
    ) -> dict:
        self.get_account_meta(account_id)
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
            "folders": [{"folder_id": "sub-1", "name": "示例应用目录"}],
            "truncated": False,
        }

    def inspect_node(self, account_id: str, node_id: str) -> dict:
        return {"fileId": node_id, "name": "示例应用目录", "type": "FOLDER", "spaceId": "s1"}

    def delete_account(self, account_id: str) -> dict:
        self.accounts.pop(account_id, None)
        return {"deleted": True, "id": account_id}


def _make_client(tmp_path: Path):
    store = SqliteStore(tmp_path / "apphub.sqlite3")
    credentials = Credentials(tmp_path / "config" / "credentials.json")
    paths = AppPaths(tmp_path / "data")
    fake = FakeDingTalk()
    repo = RepositoryService(store, credentials, paths, dingtalk=fake)
    app = FastAPI()

    @app.exception_handler(AppError)
    async def on_app_error(_request, exc: AppError):
        return JSONResponse(envelope(exc.code, exc.message))

    app.include_router(build_repositories_router(repo), prefix="/api/repositories")
    return TestClient(app), repo, store, fake


def test_dingtalk_accounts_and_settings_routes(tmp_path):
    client, _repo, store, _fake = _make_client(tmp_path)
    try:
        body = client.get("/api/repositories/dingtalk/accounts").json()
        assert body["code"] == 0
        data = body["data"]
        assert data["settings"]["dws_available"] is True
        assert data["accounts"][0]["display_name"] == "张三"
        assert data["accounts"][0]["source_count"] == 0

        updated = client.put(
            "/api/repositories/dingtalk/settings", json={"dws_path": "/opt/dws"}
        ).json()
        assert updated["code"] == 0
        assert updated["data"]["settings"]["dws_path"] == "/opt/dws"
    finally:
        store.close()


def test_dingtalk_login_routes(tmp_path):
    client, _repo, store, _fake = _make_client(tmp_path)
    try:
        started = client.post("/api/repositories/dingtalk/accounts/login", json={}).json()
        assert started["code"] == 0
        assert started["data"]["session_id"] == "sess-1"
        assert started["data"]["auth_url"].startswith("https://login.dingtalk.com/")

        status = client.get("/api/repositories/dingtalk/accounts/login/sess-1").json()
        assert status["code"] == 0
        assert status["data"]["status"] == "success"
        assert status["data"]["account"]["source_count"] == 0

        canceled = client.post(
            "/api/repositories/dingtalk/accounts/login/sess-1/cancel"
        ).json()
        assert canceled["code"] == 0
        assert canceled["data"]["status"] == "canceled"

        missing = client.get("/api/repositories/dingtalk/accounts/login/missing").json()
        assert missing["code"] == 6001
    finally:
        store.close()


def test_dingtalk_spaces_folders_add_and_delete_routes(tmp_path):
    client, repo, store, fake = _make_client(tmp_path)
    try:
        spaces = client.get("/api/repositories/dingtalk/accounts/dd-1/spaces").json()
        assert spaces["code"] == 0
        assert spaces["data"]["spaces"][0]["readable"] is True

        folders = client.get(
            "/api/repositories/dingtalk/accounts/dd-1/folders",
            params={"folder_id": "root-1"},
        ).json()
        assert folders["code"] == 0
        assert folders["data"]["folders"][0]["folder_id"] == "sub-1"

        # 知识库目录浏览：query 透传 space_id / space_type，且允许 folder_id 为空（库根）。
        wiki_folders = client.get(
            "/api/repositories/dingtalk/accounts/dd-1/folders",
            params={"space_id": "ws-1", "space_type": "orgWikiSpace"},
        ).json()
        assert wiki_folders["code"] == 0
        assert fake.folder_calls[-1] == {
            "account_id": "dd-1",
            "folder_id": "",
            "space_id": "ws-1",
            "space_type": "orgWikiSpace",
        }

        added = client.post(
            "/api/repositories/dingtalk/accounts/dd-1/spaces/add",
            json={"items": [{"space_id": "s1", "scan_depth": 2}]},
        ).json()
        assert added["code"] == 0
        assert len(added["data"]["added"]) == 1
        source_id = added["data"]["added"][0]["id"]
        assert added["data"]["settings"]["unlocked"] is True

        spaces2 = client.get("/api/repositories/dingtalk/accounts/dd-1/spaces").json()
        assert spaces2["data"]["spaces"][0]["source_count"] == 1

        blocked = client.delete("/api/repositories/dingtalk/accounts/dd-1").json()
        assert blocked["code"] == 6010
        assert source_id in blocked["message"]

        # 删除关联仓库源后即可删除授权。
        repo.update_settings({"sources": []})
        deleted = client.delete("/api/repositories/dingtalk/accounts/dd-1").json()
        assert deleted["code"] == 0
        assert deleted["data"]["deleted"] is True

        missing = client.get("/api/repositories/dingtalk/accounts/dd-1/spaces").json()
        assert missing["code"] == 6001
    finally:
        store.close()
