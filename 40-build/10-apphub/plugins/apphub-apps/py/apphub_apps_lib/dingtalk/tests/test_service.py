"""钉钉授权账号、隔离登录与空间扫描测试（全程用假客户端，不碰真实钉钉）。"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from apphub.application.shared.errors import (
    CODE_BAD_REQUEST,
    CODE_CONFIG_INVALID,
    CODE_NOT_FOUND,
    CODE_REPO_AUTH,
    AppError,
)
from apphub_apps_lib.dingtalk.runner import DwsRunner
from apphub_apps_lib.dingtalk.service import DingTalkService


class FakeClient:
    available = True
    display_path = "fake-dws"

    def __init__(self) -> None:
        self.identities: list[dict] = []
        self.spaces: list[dict] = []
        self.inspect_results: dict[str, object] = {}
        self.folders: dict[str, list[dict]] = {}
        self.wiki_folders: dict[str, list[dict]] = {}
        self.wiki_calls: list[dict] = []
        self.downloads: dict[str, dict] = {}
        self.texts: dict[str, str] = {}
        self.upload_result: dict = {}
        self.upload_calls: list[dict] = []
        self.deleted: list[str] = []
        self.deleted_calls: list[dict] = []
        self.create_calls: list[dict] = []
        self.auth_calls = 0
        self.logout_calls: list[str] = []

    def auth_status(self, account_dir: Path, *, timeout: float = 40.0) -> dict:
        self.auth_calls += 1
        if self.identities:
            idx = min(len(self.identities) - 1, max(0, self.auth_calls - 1))
            identity = self.identities[idx]
        else:
            identity = {
                "authenticated": True,
                "token_valid": True,
                "corp_id": "ding-corp",
                "corp_name": "测试公司",
                "user_id": "u-1",
                "user_name": "张三",
                "client_id": "cid",
            }
        return {"success": True, **identity}

    def list_spaces(self, account_dir: Path) -> list[dict]:
        return [dict(space) for space in self.spaces]

    def inspect_node(self, account_dir: Path, node_id: str) -> dict:
        result = self.inspect_results.get(node_id)
        if isinstance(result, Exception):
            raise result
        return dict(result or {})

    def list_folder(self, account_dir: Path, folder_id: str, **kwargs) -> dict:
        files = self.folders.get(folder_id)
        if isinstance(files, Exception):
            raise files
        return {"files": [dict(item) for item in (files or [])], "truncated": False, "pages": 1}

    def list_wiki_folder(
        self,
        account_dir: Path,
        workspace_id: str,
        folder_id: str = "",
        **kwargs,
    ) -> dict:
        self.wiki_calls.append(
            {"workspace_id": workspace_id, "folder_id": folder_id, **kwargs}
        )
        files = self.wiki_folders.get(folder_id)
        if isinstance(files, Exception):
            raise files
        return {"files": [dict(item) for item in (files or [])], "truncated": False, "pages": 1}

    def download_url(self, account_dir: Path, node_id: str) -> dict:
        return dict(self.downloads[node_id])

    def download_text(self, account_dir: Path, node_id: str, *, max_bytes: int = 512 * 1024) -> str:
        return self.texts[node_id]

    def upload_file(self, account_dir: Path, local_path: Path, **kwargs) -> dict:
        self.upload_calls.append({"path": str(local_path), **kwargs})
        return dict(self.upload_result)

    def create_folder(self, account_dir: Path, name: str, **kwargs) -> dict:
        self.create_calls.append({"name": name, **kwargs})
        return {"node_id": "new-folder", "name": name, "size": 0, "raw": {}}

    def delete_node(self, account_dir: Path, node_id: str, **kwargs) -> dict:
        self.deleted.append(node_id)
        self.deleted_calls.append({"node_id": node_id, **kwargs})
        return {"ok": True}

    def logout(self, account_dir: Path) -> dict:
        self.logout_calls.append(str(account_dir))
        return {"success": True}


class FakeLoginRunner:
    """真实拉起一个 Python 小进程模拟 dws auth login 的 URL 输出与退出。"""

    available = True
    display_path = "fake-login-dws"

    def __init__(self, *, sleep_s: float = 0.02, exit_code: int = 0, emit_url: bool = True) -> None:
        self.sleep_s = sleep_s
        self.exit_code = exit_code
        self.emit_url = emit_url
        self.spawned: list[list[str]] = []
        self.envs: list[dict] = []

    def isolated_env(self, account_dir: Path) -> dict[str, str]:
        return DwsRunner.isolated_env(account_dir)

    def spawn(self, args, *, env, cwd=None) -> subprocess.Popen:
        self.spawned.append(list(args))
        self.envs.append(dict(env))
        code = (
            "import sys, time\n"
            + (
                "print('请在浏览器中访问: https://login.dingtalk.com/oauth2/auth?client_id=abc', flush=True)\n"
                if self.emit_url
                else ""
            )
            + f"time.sleep({self.sleep_s})\n"
            + f"sys.exit({self.exit_code})\n"
        )
        return subprocess.Popen(
            [sys.executable, "-c", code],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(cwd) if cwd else None,
            env=env,
        )


def _make_service(tmp_path: Path, client: FakeClient | None = None, runner=None) -> tuple[DingTalkService, FakeClient]:
    fake_client = client or FakeClient()
    service = DingTalkService(tmp_path / "data", client=fake_client, runner=runner)
    return service, fake_client


def _wait_session(service: DingTalkService, session_id: str, timeout: float = 5.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        view = service.login_status(session_id)
        if view["status"] in ("success", "failed", "canceled"):
            return view
        time.sleep(0.02)
    return service.login_status(session_id)


def test_login_creates_isolated_account_and_lists_it(tmp_path):
    client = FakeClient()
    runner = FakeLoginRunner()
    service, _ = _make_service(tmp_path, client, runner)
    session = service.start_login()
    assert session["status"] in ("starting", "pending")
    assert session["auth_url"].startswith("https://login.dingtalk.com/oauth2/auth?")
    finished = _wait_session(service, session["session_id"])
    assert finished["status"] == "success"
    account_id = finished["account_id"]
    assert account_id
    account_dir = tmp_path / "data" / "dingtalk" / "accounts" / account_id
    assert (account_dir / "meta.json").is_file()
    meta = json.loads((account_dir / "meta.json").read_text(encoding="utf-8"))
    assert meta["runtime_dir"].startswith("slots/")
    runtime_dir = tmp_path / "data" / "dingtalk" / meta["runtime_dir"]
    assert (runtime_dir / "dws").is_dir()
    assert (runtime_dir / "keychain").is_dir()
    # 登录子进程使用独立隔离环境，且调用参数带 --no-browser / --recommend。
    assert "--no-browser" in runner.spawned[0]
    assert "--recommend" in runner.spawned[0]
    # 登录时与后续使用必须是同一隔离路径（dws 在 Windows 上按 keychain 路径派生命名空间）。
    assert Path(runner.envs[0]["DWS_CONFIG_DIR"]).resolve() == (runtime_dir / "dws").resolve()
    assert Path(runner.envs[0]["DWS_KEYCHAIN_DIR"]).resolve() == (runtime_dir / "keychain").resolve()
    accounts = service.list_accounts(check=True)
    assert [item["id"] for item in accounts] == [account_id]
    assert accounts[0]["user_name"] == "张三"
    assert accounts[0]["status"] == "active"


def test_login_supports_multiple_accounts_in_separate_dirs(tmp_path):
    client = FakeClient()
    client.identities = [
        {"authenticated": True, "token_valid": True, "corp_id": "c1", "corp_name": "公司一", "user_id": "u1", "user_name": "甲"},
        {"authenticated": True, "token_valid": True, "corp_id": "c2", "corp_name": "公司二", "user_id": "u2", "user_name": "乙"},
    ]
    runner = FakeLoginRunner()
    service, _ = _make_service(tmp_path, client, runner)
    first = service.start_login()
    first_done = _wait_session(service, first["session_id"])
    # 第二次登录前清空检查缓存，确保读到下一个身份。
    service._status_cache.clear()
    second = service.start_login()
    second_done = _wait_session(service, second["session_id"])
    assert first_done["account_id"] != second_done["account_id"]
    accounts = service.list_accounts(check=False)
    assert len(accounts) == 2
    assert {item["user_name"] for item in accounts} == {"甲", "乙"}


def test_reauth_same_account_switches_runtime_slot_and_cleans_retired(tmp_path):
    client = FakeClient()
    runner = FakeLoginRunner()
    service, _ = _make_service(tmp_path, client, runner)
    first = service.start_login()
    first_done = _wait_session(service, first["session_id"])
    account_id = first_done["account_id"]
    first_meta = service.get_account_meta(account_id)
    first_runtime = first_meta["runtime_dir"]
    assert first_runtime == f"slots/{first['session_id']}"

    # 同一账号重新授权：使用全新 slot，成功后再原子切换元数据，旧 slot 记入 retired。
    second = service.start_login(target_account_id=account_id)
    second_done = _wait_session(service, second["session_id"])
    assert second_done["status"] == "success"
    second_meta = service.get_account_meta(account_id)
    assert second_meta["runtime_dir"] == f"slots/{second['session_id']}"
    assert first_runtime in second_meta["retired_runtime_dirs"]
    assert (tmp_path / "data" / "dingtalk" / second_meta["runtime_dir"] / "dws").is_dir()
    # 旧 slot 在切换成功后立刻清理，并调用隔离 logout 清掉旧凭据。
    assert not (tmp_path / "data" / "dingtalk" / first_runtime).exists()
    assert any(first["session_id"] in item for item in client.logout_calls)

    service.delete_account(account_id)
    for slot in (first_runtime, second_meta["runtime_dir"]):
        assert not (tmp_path / "data" / "dingtalk" / slot).exists()
    assert service.list_accounts(check=False) == []


def test_cancel_login_kills_process_and_cleans_pending_dir(tmp_path):
    service, _ = _make_service(tmp_path, FakeClient(), FakeLoginRunner(sleep_s=5.0))
    session = service.start_login()
    canceled = service.cancel_login(session["session_id"])
    assert canceled["status"] == "canceled"
    pending = tmp_path / "data" / "dingtalk" / "slots" / session["session_id"]
    deadline = time.time() + 2.0
    while pending.exists() and time.time() < deadline:
        time.sleep(0.02)
    assert not pending.exists()
    assert service.login_status(session["session_id"])["status"] == "canceled"


def test_login_failure_marks_session_failed(tmp_path):
    client = FakeClient()
    client.identities = [{"authenticated": False, "message": "未登录"}]
    service, _ = _make_service(tmp_path, client, FakeLoginRunner())
    session = service.start_login()
    finished = _wait_session(service, session["session_id"])
    assert finished["status"] == "failed"
    assert "授权" in finished["error"] or "登录" in finished["error"]
    assert service.list_accounts(check=False) == []


def test_delete_account_only_removes_its_own_directory(tmp_path):
    client = FakeClient()
    service, _ = _make_service(tmp_path, client)
    acc1 = tmp_path / "data" / "dingtalk" / "accounts" / "dd-1"
    acc2 = tmp_path / "data" / "dingtalk" / "accounts" / "dd-2"
    for acc, name in ((acc1, "甲"), (acc2, "乙")):
        (acc / "dws").mkdir(parents=True)
        (acc / "meta.json").write_text(
            json.dumps({"corp_id": "c", "user_id": name, "user_name": name, "status": "active"}),
            encoding="utf-8",
        )
    service.delete_account("dd-1")
    assert not acc1.exists()
    assert acc2.exists()
    with pytest.raises(AppError) as info:
        service.get_account_meta("../escape")
    assert info.value.code == CODE_NOT_FOUND


def test_list_spaces_probes_readability_without_failing_whole_list(tmp_path):
    client = FakeClient()
    client.spaces = [
        {"space_id": "s1", "space_name": "可访问空间", "space_type": "orgSpace", "root_folder_id": "root-1"},
        {"space_id": "s2", "space_name": "无权限空间", "space_type": "orgSpace", "root_folder_id": "root-2"},
    ]
    client.inspect_results = {
        "root-1": {"fileId": "root-1", "name": "可访问空间", "type": "FOLDER", "spaceId": "s1"},
        "root-2": AppError(CODE_REPO_AUTH, "您没有权限访问该文件"),
    }
    service, _ = _make_service(tmp_path, client)
    acc = tmp_path / "data" / "dingtalk" / "accounts" / "dd-1"
    acc.mkdir(parents=True)
    (acc / "meta.json").write_text(
        json.dumps({"corp_id": "c", "user_id": "u", "user_name": "张三", "status": "active"}),
        encoding="utf-8",
    )
    result = service.list_spaces("dd-1")
    by_id = {item["space_id"]: item for item in result["spaces"]}
    assert by_id["s1"]["readable"] is True
    assert by_id["s2"]["readable"] is False
    assert "权限" in by_id["s2"]["error"]


def test_scan_folder_tree_and_collect_items_depth(tmp_path):
    client = FakeClient()
    client.folders = {
        "root": [
            {"node_id": "d1", "name": "示例应用目录", "type": "FOLDER", "size": 0},
            {"node_id": "f-top", "name": "Top_1.0.zip", "type": "FILE", "size": 10},
        ],
        "d1": [
            {"node_id": "f-rts", "name": "DemoApp_1.2.3.zip", "type": "FILE", "size": 100},
            {"node_id": "yml-rts", "name": "DemoApp_1.2.3.yml", "type": "FILE", "size": 20},
            {"node_id": "d2", "name": "新版视频", "type": "FOLDER", "size": 0},
        ],
        "d2": [
            {"node_id": "f-deep", "name": "Deep_2.0.zip", "type": "FILE", "size": 30},
        ],
    }
    client.texts["yml-rts"] = (
        "Name: DemoApp\nUri: DemoApp\nVersion: 1.2.3\nInitFile: DemoApp.exe\n"
        "Category: 主控软件\nDescription: 来自钉盘 yml\n"
    )
    service, _ = _make_service(tmp_path, client)
    acc = tmp_path / "data" / "dingtalk" / "accounts" / "dd-1"
    acc.mkdir(parents=True)
    (acc / "meta.json").write_text(
        json.dumps({"corp_id": "c", "user_id": "u", "user_name": "张三", "status": "active"}),
        encoding="utf-8",
    )
    shallow = service.collect_source_items("dd-1", "root", depth=1)
    assert [item["app_key"] for item in shallow["items"]] == ["Top"]
    mid = service.collect_source_items("dd-1", "root", depth=2)
    by_key = {item["app_key"]: item for item in mid["items"]}
    assert set(by_key) == {"Top", "DemoApp"}
    assert by_key["DemoApp"]["description"] == "来自钉盘 yml"
    assert by_key["DemoApp"]["init_file"] == "DemoApp.exe"
    deep = service.collect_source_items("dd-1", "root", depth=3)
    assert {item["app_key"] for item in deep["items"]} == {"Top", "DemoApp", "Deep"}


def test_scan_folder_tree_continues_after_subfolder_permission_error(tmp_path):
    client = FakeClient()
    client.folders = {
        "root": [
            {"node_id": "deny", "name": "无权目录", "type": "FOLDER", "size": 0},
            {"node_id": "f1", "name": "A_1.0.zip", "type": "FILE", "size": 10},
        ],
        "deny": AppError(CODE_REPO_AUTH, "无权限"),
    }
    service, _ = _make_service(tmp_path, client)
    acc = tmp_path / "data" / "dingtalk" / "accounts" / "dd-1"
    acc.mkdir(parents=True)
    (acc / "meta.json").write_text(
        json.dumps({"corp_id": "c", "user_id": "u", "user_name": "张三", "status": "active"}),
        encoding="utf-8",
    )
    result = service.collect_source_items("dd-1", "root", depth=2)
    assert [item["app_key"] for item in result["items"]] == ["A"]
    assert any("无权目录" in note for note in result["warnings"])


def test_settings_and_dws_path_validation(tmp_path):
    service, _ = _make_service(tmp_path, FakeClient())
    assert service.settings()["dws_available"] is True
    with pytest.raises(AppError) as info:
        service.update_settings({"dws_path": str(tmp_path / "not-exists")})
    assert info.value.code == CODE_CONFIG_INVALID
    fake_bin = tmp_path / "dws"
    fake_bin.write_text("fake", encoding="utf-8")
    if sys.platform != "win32":
        fake_bin.chmod(0o755)
    updated = service.update_settings({"dws_path": str(fake_bin)})
    assert updated["dws_path"] == str(fake_bin)


def test_upload_file_fills_missing_node_id_by_listing(tmp_path):
    client = FakeClient()
    client.upload_result = {"node_id": "", "name": "", "size": 0}
    client.folders = {
        "f1": [{"node_id": "uploaded-1", "name": "Demo_1.0.zip", "type": "FILE", "size": 12}],
    }
    service, _ = _make_service(tmp_path, client)
    acc = tmp_path / "data" / "dingtalk" / "accounts" / "dd-1"
    acc.mkdir(parents=True)
    (acc / "meta.json").write_text(
        json.dumps({"corp_id": "c", "user_id": "u", "user_name": "张三", "status": "active"}),
        encoding="utf-8",
    )
    local = tmp_path / "Demo_1.0.zip"
    local.write_bytes(b"zip-bytes")
    result = service.upload_file(
        "dd-1", local, folder_id="f1", space_id="s1", remote_name="Demo_1.0.zip"
    )
    assert result["node_id"] == "uploaded-1"
    assert client.upload_calls[0]["remote_name"] == "Demo_1.0.zip"


def test_dispose_cancels_pending_logins(tmp_path):
    service, _ = _make_service(tmp_path, FakeClient(), FakeLoginRunner(sleep_s=5.0))
    session = service.start_login()
    service.dispose()
    assert service.login_status(session["session_id"])["status"] == "canceled"


def test_reauth_rejects_different_identity_and_keeps_old_account(tmp_path):
    client = FakeClient()
    # 已有账号 dd-1 属于 c1/u1；重新授权时登录成 c2/u2，必须拒绝覆盖。
    client.identities = [
        {
            "authenticated": True,
            "token_valid": True,
            "corp_id": "c2",
            "corp_name": "另一家公司",
            "user_id": "u2",
            "user_name": "李四",
        }
    ]
    service, _ = _make_service(tmp_path, client, FakeLoginRunner())
    acc_dir = tmp_path / "data" / "dingtalk" / "accounts" / "dd-1"
    (acc_dir / "dws").mkdir(parents=True)
    (acc_dir / "dws" / "old.txt").write_text("old-auth", encoding="utf-8")
    (acc_dir / "meta.json").write_text(
        json.dumps(
            {
                "corp_id": "c1",
                "corp_name": "原公司",
                "user_id": "u1",
                "user_name": "张三",
                "status": "active",
            }
        ),
        encoding="utf-8",
    )
    session = service.start_login(target_account_id="dd-1")
    finished = _wait_session(service, session["session_id"])
    assert finished["status"] == "failed"
    assert "不一致" in finished["error"]
    meta = service.get_account_meta("dd-1")
    assert meta["corp_id"] == "c1" and meta["user_id"] == "u1"
    assert (acc_dir / "dws" / "old.txt").read_text(encoding="utf-8") == "old-auth"


def test_cancel_during_slow_auth_status_stays_canceled(tmp_path):
    class SlowAuthClient(FakeClient):
        def __init__(self) -> None:
            super().__init__()
            self.started = threading.Event()
            self.release = threading.Event()

        def auth_status(self, account_dir: Path, *, timeout: float = 40.0) -> dict:
            self.started.set()
            self.release.wait(timeout=3.0)
            return super().auth_status(account_dir, timeout=timeout)

    client = SlowAuthClient()
    service, _ = _make_service(tmp_path, client, FakeLoginRunner(sleep_s=0.01))
    session = service.start_login()
    assert client.started.wait(timeout=3.0)
    canceled = service.cancel_login(session["session_id"])
    assert canceled["status"] == "canceled"
    client.release.set()
    # 等后台线程从 auth_status 返回并看到 canceled，不会再写回 success 或建账号。
    for _ in range(80):
        if service.login_status(session["session_id"])["status"] == "canceled":
            time.sleep(0.05)
            break
    time.sleep(0.15)
    assert service.login_status(session["session_id"])["status"] == "canceled"
    assert service.list_accounts(check=False) == []


def test_list_spaces_probe_requires_folder_type(tmp_path):
    client = FakeClient()
    client.spaces = [
        {"space_id": "s1", "space_name": "空响应空间", "space_type": "orgSpace", "root_folder_id": "r1"},
        {"space_id": "s2", "space_name": "文件空间", "space_type": "orgSpace", "root_folder_id": "r2"},
    ]
    client.inspect_results = {
        "r1": {},
        "r2": {"fileId": "r2", "type": "FILE"},
    }
    service, _ = _make_service(tmp_path, client)
    acc = tmp_path / "data" / "dingtalk" / "accounts" / "dd-1"
    acc.mkdir(parents=True)
    (acc / "meta.json").write_text(
        json.dumps({"corp_id": "c", "user_id": "u", "user_name": "张三", "status": "active"}),
        encoding="utf-8",
    )
    result = service.list_spaces("dd-1")
    by_id = {item["space_id"]: item for item in result["spaces"]}
    assert by_id["s1"]["readable"] is False
    assert by_id["s2"]["readable"] is False


def test_list_spaces_probes_wiki_root_without_root_folder_id(tmp_path):
    client = FakeClient()
    client.spaces = [
        {
            "space_id": "ws-ok",
            "space_name": "示例知识库",
            "space_type": "orgWikiSpace",
            "root_folder_id": "",
        },
        {
            "space_id": "ws-deny",
            "space_name": "无权知识库",
            "space_type": "orgWikiSpace",
            "root_folder_id": "",
        },
    ]
    client.wiki_folders = {"": []}
    # 用 workspace_id 区分两个知识库：可访问的返回空目录，无权限的抛错。
    original = client.list_wiki_folder

    def fake_list_wiki_folder(account_dir, workspace_id, folder_id="", **kwargs):
        if workspace_id == "ws-deny":
            client.wiki_calls.append(
                {"workspace_id": workspace_id, "folder_id": folder_id, **kwargs}
            )
            raise AppError(CODE_REPO_AUTH, "您没有权限访问该知识库")
        return original(account_dir, workspace_id, folder_id, **kwargs)

    client.list_wiki_folder = fake_list_wiki_folder  # type: ignore[method-assign]
    service, _ = _make_service(tmp_path, client)
    acc = tmp_path / "data" / "dingtalk" / "accounts" / "dd-1"
    acc.mkdir(parents=True)
    (acc / "meta.json").write_text(
        json.dumps({"corp_id": "c", "user_id": "u", "user_name": "张三", "status": "active"}),
        encoding="utf-8",
    )
    result = service.list_spaces("dd-1")
    by_id = {item["space_id"]: item for item in result["spaces"]}
    assert by_id["ws-ok"]["readable"] is True
    assert by_id["ws-deny"]["readable"] is False
    assert "权限" in by_id["ws-deny"]["error"]
    assert all(call["folder_id"] == "" for call in client.wiki_calls)


def test_scan_wiki_folder_tree_handles_lowercase_types_and_extension(tmp_path):
    client = FakeClient()
    client.wiki_folders = {
        "": [
            {"nodeId": "dir-1", "name": "项目管理", "nodeType": "folder"},
            {
                "nodeId": "zip-root",
                "name": "DemoApp_1.2.3",
                "nodeType": "file",
                "extension": "zip",
                "size": 100,
            },
        ],
        "dir-1": [
            {
                "nodeId": "yml-sub",
                "name": "SubApp_1.0.0",
                "nodeType": "file",
                "extension": "yml",
                "size": 20,
            }
        ],
    }
    service, _ = _make_service(tmp_path, client)
    acc = tmp_path / "data" / "dingtalk" / "accounts" / "dd-1"
    acc.mkdir(parents=True)
    (acc / "meta.json").write_text(
        json.dumps({"corp_id": "c", "user_id": "u", "user_name": "张三", "status": "active"}),
        encoding="utf-8",
    )
    scan = service.scan_folder_tree(
        "dd-1",
        "",
        depth=2,
        space_type="orgWikiSpace",
        space_id="ws-project",
    )
    by_name = {item["rel_path"]: item for item in scan["files"]}
    assert set(by_name) == {"DemoApp_1.2.3.zip", "项目管理/SubApp_1.0.0.yml"}
    assert by_name["DemoApp_1.2.3.zip"]["folder_path"] == ""
    assert by_name["项目管理/SubApp_1.0.0.yml"]["folder_path"] == "项目管理"
    assert [call["folder_id"] for call in client.wiki_calls] == ["", "dir-1"]
    assert all(call["workspace_id"] == "ws-project" for call in client.wiki_calls)

    with pytest.raises(AppError) as info:
        service.scan_folder_tree(
            "dd-1", "", depth=2, space_type="orgWikiSpace", space_id=""
        )
    assert info.value.code == CODE_BAD_REQUEST


def test_wiki_folders_uploads_and_deletes_forward_space_context(tmp_path):
    client = FakeClient()
    client.wiki_folders = {
        "": [
            {"nodeId": "dir-1", "name": "项目管理", "nodeType": "folder"},
            {"nodeId": "file-1", "name": "说明", "nodeType": "file", "extension": "pdf"},
        ]
    }
    client.upload_result = {"node_id": "uploaded-1", "name": "Demo_1.0.zip", "size": 3}
    service, _ = _make_service(tmp_path, client)
    acc = tmp_path / "data" / "dingtalk" / "accounts" / "dd-1"
    acc.mkdir(parents=True)
    (acc / "meta.json").write_text(
        json.dumps({"corp_id": "c", "user_id": "u", "user_name": "张三", "status": "active"}),
        encoding="utf-8",
    )
    folders = service.list_folders(
        "dd-1", "", space_id="ws-project", space_type="orgWikiSpace"
    )
    assert folders["folders"] == [{"folder_id": "dir-1", "name": "项目管理"}]
    assert folders["space_type"] == "orgWikiSpace"
    assert client.wiki_calls[0]["workspace_id"] == "ws-project"
    assert client.wiki_calls[0]["folder_id"] == ""

    local = tmp_path / "Demo_1.0.zip"
    local.write_bytes(b"zip")
    uploaded = service.upload_file(
        "dd-1",
        local,
        space_id="ws-project",
        remote_name="Demo_1.0.zip",
        space_type="orgWikiSpace",
    )
    assert uploaded["node_id"] == "uploaded-1"
    assert client.upload_calls[0]["space_type"] == "orgWikiSpace"
    assert client.upload_calls[0]["space_id"] == "ws-project"

    service.create_folder(
        "dd-1", "归档", folder_id="dir-1", space_id="ws-project", space_type="orgWikiSpace"
    )
    assert client.create_calls[0]["space_type"] == "orgWikiSpace"
    service.delete_node(
        "dd-1", "uploaded-1", space_id="ws-project", space_type="orgWikiSpace"
    )
    assert client.deleted_calls[0]["space_type"] == "orgWikiSpace"
    assert client.deleted_calls[0]["space_id"] == "ws-project"


class _RawRunner:
    available = True
    display_path = "raw-fake"

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls: list[list[str]] = []

    def isolated_env(self, account_dir: Path) -> dict:
        return {}

    def run_raw_json(self, args, *, env, cwd=None, timeout=30.0):
        self.calls.append(list(args))
        if not self.responses:
            raise AssertionError("unexpected extra call")
        return self.responses.pop(0)


def test_list_folder_marks_max_pages_truncated_and_rejects_bad_envelopes(tmp_path):
    from apphub_apps_lib.dingtalk.service import DingTalkClient

    def page(cursor_next: str, name: str):
        return (
            0,
            {
                "ok": True,
                "data": {
                    "count": 1,
                    "files": [{"nodeId": f"n-{name}", "name": name, "type": "FILE", "fileSize": 1}],
                    "hasMore": True,
                    "nextCursor": cursor_next,
                },
            },
            "",
        )

    runner = _RawRunner([page("c1", "a.zip"), page("c2", "b.zip"), page("c3", "c.zip")])
    client = DingTalkClient(runner)  # type: ignore[arg-type]
    result = client.list_folder(tmp_path, "f1", max_pages=2)
    assert result["truncated"] is True
    assert [item["name"] for item in result["files"]] == ["a.zip", "b.zip"]

    # error 字段 / success:false / 缺少 files 列表都不能当成空目录。
    bad_cases = [
        (0, {"success": False, "error": {"message": "boom"}}, ""),
        (0, {"ok": True, "data": {}}, ""),
        (0, None, "not json"),
    ]
    for response in bad_cases:
        bad_client = DingTalkClient(_RawRunner([response]))  # type: ignore[arg-type]
        with pytest.raises(AppError):
            bad_client.list_folder(tmp_path, "f1")


def test_inspect_node_parses_result_envelope(tmp_path):
    from apphub_apps_lib.dingtalk.service import DingTalkClient

    class _Runner:
        available = True
        display_path = "x"

        def isolated_env(self, account_dir: Path) -> dict:
            return {}

        def run_json(self, args, *, env, cwd=None, timeout=30.0):
            return {"ok": True, "result": {"file": {"fileId": "r1", "name": "空间", "type": "FOLDER"}}}

    client = DingTalkClient(_Runner())  # type: ignore[arg-type]
    info = client.inspect_node(tmp_path, "r1")
    assert info["fileId"] == "r1"
    assert info["type"] == "FOLDER"
