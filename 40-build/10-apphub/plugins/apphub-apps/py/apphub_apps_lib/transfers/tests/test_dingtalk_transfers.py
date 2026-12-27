"""钉盘源下载：临时 URL 解析、暂停恢复刷新地址与 <名称>.exe 入口优先/回退。"""

from __future__ import annotations

import os
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
import urllib.request

from apphub_apps_lib.apps.bundle_util import detect_entry_in_dir
from apphub_apps_lib.apps.usecase import AppService
from apphub_apps_lib.outbound.app_paths import AppPaths
from apphub_apps_lib.outbound.credentials import Credentials
from apphub_apps_lib.outbound.sqlite_catalog.store import SqliteStore
from apphub_apps_lib.outbound.sqlite_catalog.transfer_store import TransferStore
from apphub_apps_lib.repositories.usecase import RepositoryService
from apphub_apps_lib.transfers.usecase import TransferService
from apphub_apps_lib.outbound.safe_http import open_safe_url

from .test_transfers import FakeFileServer, get_task, make_zip_bytes, wait_until


class FakeDingTalk:
    def __init__(self, data: bytes, *, init_file: str = "DemoApp.exe") -> None:
        self.url = ""
        self.size = len(data)
        self.init_file = init_file
        self.download_calls: list[str] = []
        self.headers: dict[str, str] = {}
        self.accounts = {
            "dd-1": {
                "id": "dd-1",
                "corp_id": "c",
                "corp_name": "测试公司",
                "user_id": "u",
                "user_name": "张三",
                "status": "active",
            }
        }

    def settings(self) -> dict:
        return {"dws_path": "", "dws_available": True, "dws_resolved_path": "fake", "dws_error": ""}

    def list_accounts(self, check: bool = True) -> list[dict]:
        return [dict(self.accounts["dd-1"])]

    def get_account_meta(self, account_id: str) -> dict:
        return dict(self.accounts[account_id])

    def list_spaces(self, account_id: str) -> dict:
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

    def inspect_node(self, account_id: str, node_id: str) -> dict:
        return {"fileId": node_id, "name": "示例软件空间", "type": "FOLDER", "spaceId": "s1"}

    def collect_source_items(
        self,
        account_id: str,
        folder_id: str,
        *,
        depth: int = 3,
        space_type: str = "",
        space_id: str = "",
    ) -> dict:
        return {
            "items": [
                {
                    "app_key": "DemoApp",
                    "version": "1.0.0",
                    "name": "DemoApp",
                    "category": "",
                    "description": "钉盘包",
                    "init_file": self.init_file,
                    "item_type": 3,
                    "size_text": "1 KB",
                    "icon": "",
                    "digest": "",
                    "extra": {
                        "download_node_id": "zip-node",
                        "zip_size_bytes": self.size,
                        "rel_path": "DemoApp_1.0.0.zip",
                        "entry_hint": self.init_file,
                    },
                }
            ],
            "warnings": [],
            "truncated": False,
        }

    def download_url(self, account_id: str, node_id: str) -> dict:
        self.download_calls.append(node_id)
        return {"url": self.url, "headers": dict(self.headers), "file_name": "DemoApp_1.0.0.zip", "file_size": self.size}


def _make_env(tmp_path: Path, fake: FakeDingTalk):
    store = SqliteStore(tmp_path / "apphub.sqlite3")
    paths = AppPaths(tmp_path / "data")
    credentials = Credentials(tmp_path / "config" / "credentials.json")
    apps = AppService(store, paths)
    repositories = RepositoryService(store, credentials, paths, dingtalk=fake)
    transfers = TransferService(store, paths, apps, repositories)
    added = repositories.dingtalk_add_sources("dd-1", {"items": [{"space_id": "s1"}]})
    source_id = added["added"][0]["id"]
    repositories.refresh(source_id)
    return transfers, apps, repositories, store, source_id


def test_dingtalk_download_prefers_name_exe_in_subdir(tmp_path):
    zip_bytes = make_zip_bytes(
        {
            "bin/DemoApp.exe": b"exe-main",
            "other.exe": b"exe-other",
            "readme.txt": b"readme",
        }
    )
    server = FakeFileServer(zip_bytes)
    fake = FakeDingTalk(zip_bytes, init_file="DemoApp.exe")
    fake.url = server.url("/DemoApp_1.0.0.zip")
    transfers, apps, _repos, store, source_id = _make_env(tmp_path, fake)
    try:
        view = transfers.start_download(
            {
                "source_id": source_id,
                "app_key": "DemoApp",
                "version": "1.0.0",
            }
        )
        assert transfers.wait_idle(8.0)
        task = get_task(store, view["id"])
        assert task["state"] == "completed", task["error"]
        app = apps.get_app(AppService.catalog_app_id(source_id, "DemoApp"))
        install = next(item for item in app["installs"] if item["id"] == task["install_id"])
        assert install["entry"] == "bin/DemoApp.exe"
        assert (Path(install["install_path"]) / "bin" / "DemoApp.exe").is_file()
        # 创建下载任务解析一次 + 真正开跑前重新换一次临时 URL。
        assert len(fake.download_calls) >= 2
        assert task["digest_actual"]
    finally:
        transfers.stop()
        server.stop()


def test_dingtalk_resume_gets_fresh_signed_url(tmp_path):
    padding = os.urandom(65536)
    zip_bytes = make_zip_bytes({"DemoApp.exe": b"exe", "padding.bin": padding})
    server_old = FakeFileServer(
        zip_bytes,
        support_range=True,
        chunk_size=8192,
        delay=0.005,
        hold_after=32768,
    )
    server_new = FakeFileServer(zip_bytes, support_range=True)
    fake = FakeDingTalk(zip_bytes, init_file="DemoApp.exe")
    fake.url = server_old.url("/signed-old.zip")
    transfers, _apps, _repos, store, source_id = _make_env(tmp_path, fake)
    try:
        view = transfers.start_download(
            {"source_id": source_id, "app_key": "DemoApp", "version": "1.0.0"}
        )
        row = get_task(store, view["id"])
        part = Path(row["part_path"])
        assert wait_until(lambda: part.exists() and part.stat().st_size >= 32768)
        transfers.pause(view["id"])
        server_old.release.set()
        assert transfers.wait_idle(5.0)
        calls_before = len(fake.download_calls)
        # 模拟旧临时地址过期：恢复时换成新的临时地址。
        fake.url = server_new.url("/signed-new.zip")
        transfers.resume(view["id"])
        assert transfers.wait_idle(8.0)
        done = get_task(store, view["id"])
        assert done["state"] == "completed", done["error"]
        assert len(fake.download_calls) > calls_before
        assert server_new.requests, "恢复后应使用重新解析的新地址"
    finally:
        transfers.stop()
        server_old.stop()
        server_new.stop()


def test_dingtalk_hint_missing_falls_back_to_generic_entry_detection(tmp_path):
    zip_bytes = make_zip_bytes({"start.bat": b"@echo off", "other.exe": b"exe"})
    server = FakeFileServer(zip_bytes)
    fake = FakeDingTalk(zip_bytes, init_file="DemoApp.exe")
    fake.url = server.url("/DemoApp_1.0.0.zip")
    transfers, apps, _repos, store, source_id = _make_env(tmp_path, fake)
    try:
        view = transfers.start_download(
            {"source_id": source_id, "app_key": "DemoApp", "version": "1.0.0"}
        )
        assert transfers.wait_idle(8.0)
        task = get_task(store, view["id"])
        assert task["state"] == "completed", task["error"]
        app = apps.get_app(AppService.catalog_app_id(source_id, "DemoApp"))
        install = next(item for item in app["installs"] if item["id"] == task["install_id"])
        assert install["entry"] == "start.bat"
    finally:
        transfers.stop()
        server.stop()


def test_detect_entry_in_dir_preferred_searches_nested_path(tmp_path):
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "DemoApp.exe").write_bytes(b"exe")
    (tmp_path / "start.bat").write_text("@echo off", encoding="utf-8")
    assert detect_entry_in_dir(tmp_path, preferred="DemoApp.exe") == "bin/DemoApp.exe"
    assert detect_entry_in_dir(tmp_path, preferred="Missing.exe") == "start.bat"


def test_dingtalk_download_sends_signed_headers_from_url_only(tmp_path):
    zip_bytes = make_zip_bytes({"DemoApp.exe": b"exe"})
    seen_headers: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            seen_headers.append({k.lower(): v for k, v in self.headers.items()})
            if self.headers.get("X-Sign") != "secret-sign":
                self.send_response(403)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(zip_bytes)))
            self.end_headers()
            self.wfile.write(zip_bytes)

        def log_message(self, *args):
            return

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    server_url = f"http://127.0.0.1:{httpd.server_address[1]}/signed.zip"
    fake = FakeDingTalk(zip_bytes, init_file="DemoApp.exe")
    fake.url = server_url
    fake.headers = {"X-Sign": "secret-sign"}
    transfers, _apps, _repos, store, source_id = _make_env(tmp_path, fake)
    try:
        view = transfers.start_download(
            {"source_id": source_id, "app_key": "DemoApp", "version": "1.0.0"}
        )
        assert transfers.wait_idle(8.0)
        task = get_task(store, view["id"])
        assert task["state"] == "completed", task["error"]
        assert any(h.get("x-sign") == "secret-sign" for h in seen_headers)
    finally:
        transfers.stop()
        httpd.shutdown()
        httpd.server_close()


def test_safe_http_redirect_strips_signature_cross_origin_and_keeps_same_origin(tmp_path):
    seen_other: list[dict] = []

    class OtherHandler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            seen_other.append({k.lower(): v for k, v in self.headers.items()})
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            return

    other = ThreadingHTTPServer(("127.0.0.1", 0), OtherHandler)
    other_thread = threading.Thread(target=other.serve_forever, daemon=True)
    other_thread.start()
    other_url = f"http://127.0.0.1:{other.server_address[1]}/landing"
    seen_main: list[dict] = []

    class MainHandler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            seen_main.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}})
            if self.path == "/cross":
                self.send_response(302)
                self.send_header("Location", other_url)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.path == "/same":
                self.send_response(302)
                self.send_header("Location", "/final")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            return

    main = ThreadingHTTPServer(("127.0.0.1", 0), MainHandler)
    main_thread = threading.Thread(target=main.serve_forever, daemon=True)
    main_thread.start()
    base = f"http://127.0.0.1:{main.server_address[1]}"
    try:
        req = urllib.request.Request(
            base + "/same", headers={"X-Sign": "secret", "User-Agent": "apphub/0.1"}
        )
        with open_safe_url(req, timeout=5) as response:
            assert response.read() == b"ok"
        final_same = next(item for item in seen_main if item["path"] == "/final")
        assert final_same["headers"].get("x-sign") == "secret"

        req2 = urllib.request.Request(
            base + "/cross", headers={"X-Sign": "secret", "User-Agent": "apphub/0.1"}
        )
        with open_safe_url(req2, timeout=5) as response:
            assert response.read() == b"ok"
        assert seen_other and "x-sign" not in seen_other[0]
        assert seen_other[0].get("user-agent") == "apphub/0.1"
    finally:
        main.shutdown()
        main.server_close()
        other.shutdown()
        other.server_close()
