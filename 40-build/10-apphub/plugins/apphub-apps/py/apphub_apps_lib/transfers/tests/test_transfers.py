"""P4 传输：下载/暂停-Range 续传/回退/取消清理/校验/重启恢复/并发限制/zip slip。"""

from __future__ import annotations

import hashlib
import io
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from apphub_apps_lib.outbound.app_paths import AppPaths
from apphub_apps_lib.outbound.credentials import Credentials
from apphub_apps_lib.outbound.sqlite_catalog.store import SqliteStore
from apphub_apps_lib.outbound.sqlite_catalog.transfer_store import TransferStore
from apphub_apps_lib.apps.usecase import AppService
from apphub_apps_lib.repositories.usecase import RepositoryService
from apphub.application.shared.errors import (
    CODE_BAD_REQUEST,
    CODE_NOT_FOUND,
    CODE_REPO_LOCKED,
    CODE_TRANSFER_STATE,
    AppError,
)
from apphub_apps_lib.transfers.usecase import TransferService


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make_zip_bytes(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


class FakeFileServer:
    """本地可控 HTTP 假源：支持 Range/206、忽略 Range、限速、分段暂停、鉴权。"""

    def __init__(
        self,
        data: bytes,
        *,
        support_range: bool = True,
        etag: str = '"v1"',
        require_auth: str = "",
        chunk_size: int = 64 * 1024,
        delay: float = 0.0,
        hold_after: int | None = None,
    ) -> None:
        self.data = data
        self.support_range = support_range
        self.etag = etag
        self.require_auth = require_auth
        self.chunk_size = chunk_size
        self.delay = delay
        self.hold_after = hold_after
        self.release = threading.Event()
        self.requests: list[dict] = []
        self.ranges: list[str] = []
        self.active = 0
        self.max_active = 0
        self._lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                headers = {k.lower(): v for k, v in self.headers.items()}
                outer.requests.append({"path": self.path, "headers": headers})
                auth = headers.get("authorization") or ""
                if outer.require_auth and auth != outer.require_auth:
                    self.send_response(401)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                range_header = headers.get("range") or ""
                if range_header:
                    outer.ranges.append(range_header)
                data = outer.data
                status = 200
                body = data
                extra_headers = {"Accept-Ranges": "bytes" if outer.support_range else "none"}
                if outer.etag:
                    extra_headers["ETag"] = outer.etag
                if outer.support_range and range_header.startswith("bytes="):
                    spec = range_header.split("=", 1)[1]
                    start_text, _, end_text = spec.partition("-")
                    try:
                        start = int(start_text) if start_text else 0
                        end = int(end_text) if end_text else len(data) - 1
                    except ValueError:
                        start, end = 0, len(data) - 1
                    if start >= len(data):
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{len(data)}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    end = min(end, len(data) - 1)
                    body = data[start : end + 1]
                    status = 206
                    extra_headers["Content-Range"] = f"bytes {start}-{end}/{len(data)}"
                with outer._lock:
                    outer.active += 1
                    outer.max_active = max(outer.max_active, outer.active)
                try:
                    self.send_response(status)
                    self.send_header("Content-Length", str(len(body)))
                    for key, value in extra_headers.items():
                        self.send_header(key, value)
                    self.end_headers()
                    sent = 0
                    held = False
                    while sent < len(body):
                        take = min(outer.chunk_size, len(body) - sent)
                        if (
                            outer.hold_after is not None
                            and not held
                            and sent < outer.hold_after < sent + take
                        ):
                            take = outer.hold_after - sent
                        try:
                            self.wfile.write(body[sent : sent + take])
                            self.wfile.flush()
                        except OSError:
                            return
                        sent += take
                        if (
                            outer.hold_after is not None
                            and not held
                            and sent >= outer.hold_after
                        ):
                            held = True
                            outer.release.wait(timeout=5.0)
                        if outer.delay:
                            time.sleep(outer.delay)
                finally:
                    with outer._lock:
                        outer.active -= 1

            def log_message(self, *args):
                return

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def url(self, path: str = "/package.zip") -> str:
        return self.base + path

    def stop(self) -> None:
        self.release.set()
        self.httpd.shutdown()
        self.httpd.server_close()


def make_env(tmp_path: Path):
    store = SqliteStore(tmp_path / "apphub.sqlite3")
    credentials = Credentials(tmp_path / "config" / "credentials.json")
    paths = AppPaths(tmp_path / "data")
    apps = AppService(store, paths)
    repositories = RepositoryService(store, credentials, paths)
    transfers = TransferService(store, paths, apps, repositories)
    return transfers, apps, repositories, store, paths, credentials


def configure_source(
    repositories: RepositoryService,
    *,
    source_id: str = "src",
    token: str = "tok",
    is_public: bool = False,
    enabled: bool = True,
    url: str = "http://127.0.0.1:9/ws",
):
    return repositories.update_settings(
        {
            "sources": [
                {
                    "id": source_id,
                    "name": "本地测试源",
                    "url": url,
                    "protocol": "appbox",
                    "token": token,
                    "is_public": is_public,
                    "enabled": enabled,
                }
            ]
        }
    )


def wait_until(predicate, timeout: float = 6.0, interval: float = 0.01) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


def get_task(store: SqliteStore, task_id: str) -> dict:
    row = TransferStore(store).get(task_id)
    assert row is not None
    return row


def test_download_zip_success_installs_unverified(tmp_path):
    transfers, apps, repositories, store, paths, _ = make_env(tmp_path)
    data = make_zip_bytes(
        {
            "demo.exe": b"exe",
            "apphub.yaml": b"schemaVersion: 1\nservices:\n  - id: api\n    modes:\n      run: {}\n",
        }
    )
    server = FakeFileServer(data)
    try:
        configure_source(repositories)
        transfers.start()
        view = transfers.start_download(
            {
                "source_id": "src",
                "app_key": "demo",
                "version": "1.0",
                "name": "Demo",
                "url": server.url("/demo_1.0.zip"),
            }
        )
        assert transfers.wait_idle(8.0)
        task = get_task(store, view["id"])
        assert task["state"] == "completed"
        assert "authorization" not in server.requests[0]["headers"]
        assert task["received_bytes"] == task["total_bytes"] == len(data)
        assert task["digest_actual"] == sha256(data)
        assert task["digest_expected"] == ""
        assert task["install_id"]

        app_id = AppService.catalog_app_id("src", "demo")
        app = apps.get_app(app_id)
        install = next(item for item in app["installs"] if item["id"] == task["install_id"])
        assert app["active_install_id"] == install["id"]
        assert install["risk"] == "unverified"
        assert install["kind"] == "managed"
        assert install["entry"] == "demo.exe"
        assert install["source_id"] == "src"
        install_dir = Path(install["install_path"])
        assert paths.apps.resolve() in install_dir.resolve().parents
        assert (install_dir / "demo.exe").is_file()
        assert app["has_bundle"] is True
        assert app["bundle_services"] == ["api"]
    finally:
        transfers.stop()
        server.stop()


def test_download_verifies_expected_digest(tmp_path):
    transfers, apps, repositories, store, _, _ = make_env(tmp_path)
    data = make_zip_bytes({"demo.exe": b"verified"})
    expected = sha256(data)
    server = FakeFileServer(data)
    try:
        configure_source(repositories)
        view = transfers.start_download(
            {
                "source_id": "src",
                "app_key": "demo",
                "version": "2.0",
                "url": server.url("/pkg.zip"),
                "digest": expected,
            }
        )
        assert transfers.wait_idle(8.0)
        task = get_task(store, view["id"])
        assert task["state"] == "completed"
        assert task["digest_actual"] == expected
        assert task["error"] == ""
        app = apps.get_app(AppService.catalog_app_id("src", "demo"))
        install = app["installs"][0]
        assert install["risk"] == "verified"
        assert install["digest"] == expected
    finally:
        transfers.stop()
        server.stop()


def test_download_digest_mismatch_fails(tmp_path):
    transfers, _, repositories, store, _, _ = make_env(tmp_path)
    data = make_zip_bytes({"demo.exe": b"bad"})
    server = FakeFileServer(data)
    try:
        configure_source(repositories)
        view = transfers.start_download(
            {
                "source_id": "src",
                "app_key": "demo",
                "version": "1.0",
                "url": server.url("/pkg.zip"),
                "digest": "0" * 64,
            }
        )
        assert transfers.wait_idle(8.0)
        task = get_task(store, view["id"])
        assert task["state"] == "failed"
        assert "SHA-256 校验失败" in task["error"]
        assert task["digest_actual"] == sha256(data)
        assert task["install_id"] == ""
    finally:
        transfers.stop()
        server.stop()


def test_download_single_file_installs_with_init_file(tmp_path):
    transfers, apps, repositories, store, paths, _ = make_env(tmp_path)
    data = b"single-file-content"
    server = FakeFileServer(data)
    try:
        configure_source(repositories)
        view = transfers.start_download(
            {
                "source_id": "src",
                "app_key": "tool",
                "version": "0.1",
                "url": server.url("/tool.exe"),
                "init_file": "tool.exe",
            }
        )
        assert transfers.wait_idle(8.0)
        task = get_task(store, view["id"])
        assert task["state"] == "completed"
        app = apps.get_app(AppService.catalog_app_id("src", "tool"))
        install = next(item for item in app["installs"] if item["id"] == task["install_id"])
        assert install["entry"] == "tool.exe"
        saved = Path(install["install_path"]) / "tool.exe"
        assert saved.is_file()
        assert saved.read_bytes() == data
        assert paths.apps.resolve() in saved.resolve().parents
    finally:
        transfers.stop()
        server.stop()


def test_pause_and_resume_uses_range_and_validates_206(tmp_path):
    transfers, apps, repositories, store, _, _ = make_env(tmp_path)
    data = bytes(range(256)) * 1024  # 256 KiB
    server = FakeFileServer(
        data,
        support_range=True,
        chunk_size=8192,
        delay=0.005,
        hold_after=65536,
    )
    try:
        configure_source(repositories)
        view = transfers.start_download(
            {
                "source_id": "src",
                "app_key": "bigapp",
                "version": "1.0",
                "url": server.url("/bigapp.zip"),
            }
        )
        task_row = get_task(store, view["id"])
        part_path = Path(task_row["part_path"])
        assert wait_until(lambda: part_path.exists() and part_path.stat().st_size >= 65536)
        paused = transfers.pause(view["id"])
        assert paused["state"] == "paused"
        server.release.set()
        assert transfers.wait_idle(5.0)
        paused_row = get_task(store, view["id"])
        assert paused_row["state"] == "paused"
        offset = part_path.stat().st_size
        assert 0 < offset < len(data)
        server.hold_after = None
        resumed = transfers.resume(view["id"])
        assert resumed["state"] in ("downloading", "queued")
        assert transfers.wait_idle(8.0)
        done = get_task(store, view["id"])
        assert done["state"] == "completed"
        assert any(item.startswith(f"bytes={offset}-") for item in server.ranges)
        assert done["received_bytes"] == done["total_bytes"] == len(data)
        app = apps.get_app(AppService.catalog_app_id("src", "bigapp"))
        install = next(item for item in app["installs"] if item["id"] == done["install_id"])
        assert not zipfile.is_zipfile(Path(install["install_path"]))
        # 非 zip 单文件默认按 URL 文件名落盘，并保留完整内容
        saved_files = [p for p in Path(install["install_path"]).iterdir() if p.is_file()]
        assert len(saved_files) == 1
        assert saved_files[0].stat().st_size == len(data)
    finally:
        transfers.stop()
        server.stop()


def test_resume_when_server_ignores_range_restarts_from_zero(tmp_path):
    transfers, _, repositories, store, _, _ = make_env(tmp_path)
    data = b"A" * 131072
    server = FakeFileServer(
        data,
        support_range=False,
        chunk_size=8192,
        delay=0.005,
        hold_after=32768,
    )
    try:
        configure_source(repositories)
        view = transfers.start_download(
            {
                "source_id": "src",
                "app_key": "fallback",
                "version": "1.0",
                "url": server.url("/fallback.bin"),
                "init_file": "fallback.bin",
            }
        )
        row = get_task(store, view["id"])
        part = Path(row["part_path"])
        assert wait_until(lambda: part.exists() and part.stat().st_size >= 32768)
        transfers.pause(view["id"])
        server.release.set()
        assert transfers.wait_idle(5.0)
        assert get_task(store, view["id"])["state"] == "paused"
        assert part.stat().st_size == 32768
        server.hold_after = None
        transfers.resume(view["id"])
        assert transfers.wait_idle(8.0)
        done = get_task(store, view["id"])
        assert done["state"] == "completed"
        assert "不支持断点续传" in done["error"]
        assert done["received_bytes"] == len(data)
        assert done["digest_actual"] == sha256(data)
        # 续传确实发了 Range，但服务端返回 200 从头重下
        assert any(item.startswith("bytes=32768-") for item in server.ranges)
    finally:
        transfers.stop()
        server.stop()


def test_cancel_cleans_part_and_staging(tmp_path):
    transfers, _, repositories, store, _, _ = make_env(tmp_path)
    data = b"B" * (256 * 1024)
    server = FakeFileServer(data, chunk_size=8192, delay=0.02)
    try:
        configure_source(repositories)
        view = transfers.start_download(
            {
                "source_id": "src",
                "app_key": "cancelme",
                "version": "1.0",
                "url": server.url("/cancel.bin"),
                "init_file": "cancel.bin",
            }
        )
        row = get_task(store, view["id"])
        part = Path(row["part_path"])
        assert wait_until(lambda: part.exists() and part.stat().st_size > 0)
        canceled = transfers.cancel(view["id"])
        assert canceled["state"] == "canceled"
        done = get_task(store, view["id"])
        assert done["state"] == "canceled"
        assert done["cleanup_paths_json"] == "[]"
        assert done["error"] == ""
        assert not part.exists()
        assert not Path(done["target_path"]).exists()
        staging_dir = Path(row["part_path"]).parent.parent / "staging" / f"install-{view['id']}"
        assert not staging_dir.exists()
    finally:
        transfers.stop()
        server.stop()


def test_cleanup_retries_failed_task_leftovers(tmp_path):
    transfers, _, repositories, store, paths, _ = make_env(tmp_path)
    data = make_zip_bytes({"demo.exe": b"x"})
    server = FakeFileServer(data)
    try:
        configure_source(repositories)
        view = transfers.start_download(
            {
                "source_id": "src",
                "app_key": "cleanup",
                "version": "1.0",
                "url": server.url("/pkg.zip"),
                "digest": "f" * 64,
            }
        )
        assert transfers.wait_idle(8.0)
        row = get_task(store, view["id"])
        assert row["state"] == "failed"
        target = Path(row["target_path"])
        assert target.exists()  # 校验失败后保留现场，等待清理
        leftover_dir = paths.staging / f"install-{view['id']}"
        leftover_dir.mkdir(parents=True, exist_ok=True)
        (leftover_dir / "junk.txt").write_text("junk", encoding="utf-8")
        cleaned = transfers.cleanup(view["id"])
        assert cleaned["state"] == "failed"
        assert not target.exists()
        assert not leftover_dir.exists()
        assert get_task(store, view["id"])["cleanup_paths_json"] == "[]"
        # 幂等重试
        again = transfers.cleanup(view["id"])
        assert again["state"] == "failed"
    finally:
        transfers.stop()
        server.stop()


def test_restart_keeps_paused_and_completed_states_then_resumes(tmp_path):
    transfers, _, repositories, store, paths, credentials = make_env(tmp_path)
    data = b"C" * 131072
    server = FakeFileServer(
        data,
        support_range=True,
        chunk_size=8192,
        delay=0.005,
        hold_after=32768,
    )
    try:
        configure_source(repositories)
        view = transfers.start_download(
            {
                "source_id": "src",
                "app_key": "restart",
                "version": "1.0",
                "url": server.url("/restart.bin"),
                "init_file": "restart.bin",
            }
        )
        row = get_task(store, view["id"])
        part = Path(row["part_path"])
        assert wait_until(lambda: part.exists() and part.stat().st_size >= 32768)
        transfers.pause(view["id"])
        server.release.set()
        assert transfers.wait_idle(5.0)
        assert get_task(store, view["id"])["state"] == "paused"
        transfers.stop()

        # 模拟进程重启：同一数据库/目录重新构造服务
        store2 = SqliteStore(tmp_path / "apphub.sqlite3")
        paths2 = AppPaths(tmp_path / "data")
        apps2 = AppService(store2, paths2)
        repos2 = RepositoryService(store2, credentials, paths2)
        transfers2 = TransferService(store2, paths2, apps2, repos2)
        assert get_task(store2, view["id"])["state"] == "paused"
        transfers2.start()
        time.sleep(0.15)
        # start() 不自动重启 paused 任务
        assert get_task(store2, view["id"])["state"] == "paused"
        server.hold_after = None
        resumed_ids = transfers2.resume_paused()
        assert view["id"] in resumed_ids
        assert transfers2.wait_idle(8.0)
        done = get_task(store2, view["id"])
        assert done["state"] == "completed"
        assert done["received_bytes"] == len(data)
        transfers2.stop()
    finally:
        transfers.stop()
        server.stop()


def test_concurrency_cap_is_two(tmp_path):
    transfers, _, repositories, store, _, _ = make_env(tmp_path)
    data = b"D" * (128 * 1024)
    server = FakeFileServer(data, chunk_size=8192, delay=0.04)
    try:
        configure_source(repositories)
        transfers.start()
        ids = []
        for index in range(3):
            ids.append(
                transfers.start_download(
                    {
                        "source_id": "src",
                        "app_key": f"app{index}",
                        "version": "1.0",
                        "url": server.url(f"/app{index}.bin"),
                        "init_file": f"app{index}.bin",
                    }
                )["id"]
            )
        max_downloading = 0
        deadline = time.time() + 10
        while time.time() < deadline:
            states = [row["state"] for row in TransferStore(store).list_tasks()]
            max_downloading = max(max_downloading, states.count("downloading"))
            if transfers.wait_idle(0.01):
                break
        assert transfers.wait_idle(15.0)
        assert all(get_task(store, task_id)["state"] == "completed" for task_id in ids)
        assert max_downloading <= 2
        assert max_downloading == 2
    finally:
        transfers.stop()
        server.stop()


def test_zip_slip_rejected_during_install(tmp_path):
    transfers, _, repositories, store, paths, _ = make_env(tmp_path)
    data = make_zip_bytes({"../evil.txt": b"evil", "ok.exe": b"ok"})
    server = FakeFileServer(data)
    try:
        configure_source(repositories)
        view = transfers.start_download(
            {
                "source_id": "src",
                "app_key": "slip",
                "version": "1.0",
                "url": server.url("/slip.zip"),
            }
        )
        assert transfers.wait_idle(8.0)
        done = get_task(store, view["id"])
        assert done["state"] == "failed"
        assert "ZIP 解压失败" in done["error"]
        assert "越界" in done["error"]
        assert done["install_id"] == ""
        assert not (tmp_path / "evil.txt").exists()
        assert not any(p.name == "evil.txt" for p in paths.apps.rglob("*"))
    finally:
        transfers.stop()
        server.stop()


def test_transfer_endpoints_locked_without_source_and_token(tmp_path):
    transfers, _, repositories, store, _, _ = make_env(tmp_path)
    server = FakeFileServer(b"x")
    try:
        transfers.start()
        with pytest.raises(AppError) as exc:
            transfers.list_transfers()
        assert exc.value.code == CODE_REPO_LOCKED
        with pytest.raises(AppError) as exc2:
            transfers.start_download(
                {
                    "source_id": "src",
                    "app_key": "a",
                    "version": "1",
                    "url": server.url("/x"),
                }
            )
        assert exc2.value.code == CODE_REPO_LOCKED
        assert server.requests == []  # 未解锁不得发起外网请求
    finally:
        transfers.stop()
        server.stop()


def test_download_task_reused_for_same_source_app_version(tmp_path):
    transfers, _, repositories, store, _, _ = make_env(tmp_path)
    data = b"E" * (64 * 1024)
    server = FakeFileServer(data, chunk_size=8192, delay=0.02)
    try:
        configure_source(repositories)
        payload = {
            "source_id": "src",
            "app_key": "same",
            "version": "1.0",
            "url": server.url("/same.bin"),
            "init_file": "same.bin",
        }
        first = transfers.start_download(payload)
        second = transfers.start_download({**payload, "url": server.url("/other.bin")})
        assert first["id"] == second["id"]
        assert transfers.wait_idle(8.0)
        third = transfers.start_download(payload)
        assert third["id"] == first["id"]
        assert third["state"] == "completed"
        assert len(server.requests) == 1
    finally:
        transfers.stop()
        server.stop()


def test_http_auth_failure_marks_task_failed(tmp_path):
    transfers, _, repositories, store, _, _ = make_env(tmp_path)
    server = FakeFileServer(b"x", require_auth="Bearer right-token")
    try:
        configure_source(repositories, token="wrong-token", is_public=False, url=server.url("/"))
        view = transfers.start_download(
            {
                "source_id": "src",
                "app_key": "auth",
                "version": "1.0",
                "url": server.url("/x.bin"),
            }
        )
        assert transfers.wait_idle(8.0)
        done = get_task(store, view["id"])
        assert done["state"] == "failed"
        assert "认证" in done["error"]
        assert server.requests[0]["headers"].get("authorization") == "Bearer wrong-token"
    finally:
        transfers.stop()
        server.stop()


def test_invalid_state_transitions_and_missing_task(tmp_path):
    transfers, _, repositories, store, paths, _ = make_env(tmp_path)
    # 本地目录源：允许本地 zip（HTTP 源返回 file:// 或本机路径会被拒绝，见安全边界）
    local_zip = tmp_path / "local_1.0.zip"
    local_zip.write_bytes(make_zip_bytes({"app.exe": b"x"}))
    try:
        configure_source(repositories, url=str(tmp_path))
        view = transfers.start_download(
            {
                "source_id": "src",
                "app_key": "local",
                "version": "1.0",
            }
        )
        assert transfers.wait_idle(8.0)
        done = get_task(store, view["id"])
        assert done["state"] == "completed"
        with pytest.raises(AppError) as exc:
            transfers.pause(view["id"])
        assert exc.value.code == CODE_TRANSFER_STATE
        with pytest.raises(AppError) as exc2:
            transfers.resume(view["id"])
        assert exc2.value.code == CODE_TRANSFER_STATE
        with pytest.raises(AppError) as exc3:
            transfers.cancel(view["id"])
        assert exc3.value.code == CODE_TRANSFER_STATE
        with pytest.raises(AppError) as exc4:
            transfers.cleanup(view["id"])
        assert exc4.value.code == CODE_TRANSFER_STATE
        with pytest.raises(AppError) as exc5:
            transfers.pause("missing-task")
        assert exc5.value.code == CODE_NOT_FOUND
    finally:
        transfers.stop()
def test_concurrent_same_download_creates_single_task(tmp_path):
    transfers, _, repositories, store, paths, _ = make_env(tmp_path)
    local_zip = tmp_path / "dup_1.0.zip"
    local_zip.write_bytes(make_zip_bytes({"app.exe": b"x"}))
    configure_source(repositories, url=str(tmp_path))
    results: list[dict] = []
    errors: list[Exception] = []
    barrier = threading.Barrier(2)

    def worker():
        try:
            barrier.wait(timeout=5)
            results.append(
                transfers.start_download({"source_id": "src", "app_key": "dup", "version": "1.0"})
            )
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for item in threads:
        item.start()
    for item in threads:
        item.join()
    try:
        assert errors == []
        assert len(results) == 2
        assert results[0]["id"] == results[1]["id"], "并发双击必须复用同一任务"
        assert len(store.query("SELECT * FROM transfers")) == 1
        assert transfers.wait_idle(8.0)
    finally:
        transfers.stop()


def test_http_source_rejects_local_file_url(tmp_path):
    transfers, _, repositories, store, paths, _ = make_env(tmp_path)
    configure_source(repositories)  # HTTP 源
    try:
        with pytest.raises(AppError) as info:
            transfers.start_download(
                {
                    "source_id": "src",
                    "app_key": "evil",
                    "version": "1.0",
                    "url": "file:///etc/passwd",
                }
            )
        assert info.value.code == CODE_BAD_REQUEST
        assert "HTTP" in info.value.message
    finally:
        transfers.stop()
@pytest.mark.parametrize("bad", ["../secret.txt", "/abs.txt", "C:/secret.txt", "a/../../secret.txt", "..\\secret.txt"])
def test_init_file_must_be_relative(tmp_path, bad):
    transfers, _, repositories, store, paths, _ = make_env(tmp_path)
    configure_source(repositories, url=str(tmp_path))
    try:
        with pytest.raises(AppError) as info:
            transfers.start_download(
                {
                    "source_id": "src",
                    "app_key": "x",
                    "version": "1.0",
                    "item_type": 2,
                    "init_file": bad,
                }
            )
        assert info.value.code == CODE_BAD_REQUEST
        assert "init_file" in info.value.message
        assert store.query("SELECT * FROM transfers") == []
    finally:
        transfers.stop()


def insert_transfer_row(
    store: SqliteStore,
    task_id: str,
    state: str,
    *,
    cleanup_paths: list[str] | None = None,
    error: str = "",
    install_id: str = "",
) -> None:
    TransferStore(store).insert(
        {
            "id": task_id,
            "source_id": "src",
            "app_key": "demo",
            "version": "1.0",
            "name": task_id,
            "url": "http://127.0.0.1:9/pkg.zip",
            "kind": "download",
            "state": state,
            "part_path": "",
            "target_path": "",
            "cleanup_paths": cleanup_paths or [],
            "error": error,
            "install_id": install_id,
        }
    )


def test_clear_history_removes_only_selected_completed_and_canceled_clean(tmp_path):
    transfers, _, repositories, store, paths, _ = make_env(tmp_path)
    configure_source(repositories)
    # 已完成任务对应的安装记录与安装文件：清历史只能删 transfers 行，不能动它们。
    install_dir = paths.apps / "demo" / "1.0"
    install_dir.mkdir(parents=True, exist_ok=True)
    installed_file = install_dir / "demo.exe"
    installed_file.write_bytes(b"installed")
    store.execute(
        "INSERT INTO installs (id, app_id, version, name, kind, install_path, entry, "
        "manifest_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "inst-1",
            "demo",
            "1.0",
            "Demo",
            "managed",
            str(install_dir),
            "demo.exe",
            "[]",
            1.0,
            1.0,
        ),
    )
    store.execute(
        "INSERT INTO active_installs (app_id, install_id, updated_at) VALUES (?, ?, ?)",
        ("demo", "inst-1", 1.0),
    )

    insert_transfer_row(store, "done-1", "completed", install_id="inst-1")
    insert_transfer_row(store, "done-2", "completed", install_id="inst-1")
    insert_transfer_row(store, "cancel-ok", "canceled")
    insert_transfer_row(
        store, "cancel-paths", "canceled", cleanup_paths=[str(tmp_path / "left.part")]
    )
    insert_transfer_row(
        store, "cancel-err", "canceled", error="清理未完成：1 项待重试"
    )
    insert_transfer_row(store, "failed-1", "failed", cleanup_paths=[str(tmp_path / "x")])
    insert_transfer_row(store, "queued-1", "queued")
    insert_transfer_row(store, "downloading-1", "downloading")
    insert_transfer_row(store, "paused-1", "paused")

    removed = transfers.clear_transfers(
        [
            "done-1",
            "done-1",  # 重复 id 不重复计数
            "cancel-ok",
            "cancel-paths",
            "cancel-err",
            "failed-1",
            "queued-1",
            "downloading-1",
            "paused-1",
            "no-such-id",
        ]
    )
    assert removed == {"removed": 2}

    remaining = {row["id"] for row in TransferStore(store).list_tasks()}
    assert remaining == {
        "done-2",
        "cancel-paths",
        "cancel-err",
        "failed-1",
        "queued-1",
        "downloading-1",
        "paused-1",
    }
    # 安装记录与安装文件原样保留
    assert store.query_one("SELECT * FROM installs WHERE id = ?", ("inst-1",))
    active = store.query_one(
        "SELECT * FROM active_installs WHERE app_id = ?", ("demo",)
    )
    assert active and active["install_id"] == "inst-1"
    assert installed_file.is_file() and installed_file.read_bytes() == b"installed"


def test_clear_history_empty_or_missing_ids_never_deletes_all(tmp_path):
    transfers, _, repositories, store, _, _ = make_env(tmp_path)
    configure_source(repositories)
    insert_transfer_row(store, "done-1", "completed")
    insert_transfer_row(store, "cancel-ok", "canceled")
    assert len(TransferStore(store).list_tasks()) == 2

    assert transfers.clear_transfers(None) == {"removed": 0}
    assert transfers.clear_transfers([]) == {"removed": 0}
    assert transfers.clear_transfers(["", "  "]) == {"removed": 0}
    # 存储层同样兜底：空列表不会拼出无 WHERE 的 DELETE
    assert TransferStore(store).delete_clearable([]) == 0
    assert len(TransferStore(store).list_tasks()) == 2

    with pytest.raises(AppError) as exc:
        transfers.clear_transfers("done-1")  # type: ignore[arg-type]
    assert exc.value.code == CODE_BAD_REQUEST
    with pytest.raises(AppError) as exc2:
        transfers.clear_transfers(["done-1", 123])  # type: ignore[list-item]
    assert exc2.value.code == CODE_BAD_REQUEST
    assert len(TransferStore(store).list_tasks()) == 2


def test_clear_history_blocks_while_cancel_in_progress(tmp_path):
    """取消已把状态写成 canceled 但清理尚未写回时，清历史必须挡住，避免丢掉清理入口。"""
    transfers, _, repositories, store, _, _ = make_env(tmp_path)
    data = b"B" * (256 * 1024)
    server = FakeFileServer(data, chunk_size=8192, delay=0.02)
    entered = threading.Event()
    release = threading.Event()
    original_cleanup = transfers._cleanup_paths_for_row

    def slow_cleanup(row):
        entered.set()
        assert release.wait(5.0)
        return original_cleanup(row)

    transfers._cleanup_paths_for_row = slow_cleanup
    try:
        configure_source(repositories)
        view = transfers.start_download(
            {
                "source_id": "src",
                "app_key": "cancelclear",
                "version": "1.0",
                "url": server.url("/cancel.bin"),
                "init_file": "cancel.bin",
            }
        )
        row = get_task(store, view["id"])
        part = Path(row["part_path"])
        assert wait_until(lambda: part.exists() and part.stat().st_size > 0)

        result: dict = {}

        def do_cancel():
            try:
                result["view"] = transfers.cancel(view["id"])
            except Exception as exc:  # noqa: BLE001 - 回传线程异常给断言
                result["error"] = exc

        worker = threading.Thread(target=do_cancel, daemon=True)
        worker.start()
        assert entered.wait(5.0)
        # 此时状态已是 canceled，但清理还没写回，cleanup_paths_json 仍带着待清理路径
        mid = get_task(store, view["id"])
        assert mid["state"] == "canceled"
        assert mid["cleanup_paths_json"] not in ("", "[]")
        assert transfers.clear_transfers([view["id"]]) == {"removed": 0}
        assert get_task(store, view["id"])["state"] == "canceled"

        release.set()
        worker.join(timeout=5.0)
        assert "error" not in result
        assert result["view"]["state"] == "canceled"
        # 取消收尾后没有待清理残留，记录才允许被清掉
        assert get_task(store, view["id"])["cleanup_paths_json"] == "[]"
        assert transfers.clear_transfers([view["id"]]) == {"removed": 1}
        assert TransferStore(store).get(view["id"]) is None
    finally:
        release.set()
        transfers.stop()
        server.stop()


@pytest.mark.parametrize("action", ["cancel", "cleanup"])
def test_clear_history_blocks_during_file_cleanup(tmp_path, action):
    """DB 条件看起来可清（canceled + 空清理路径），但 cancel 正在进行时也不能删。"""
    transfers, _, repositories, store, _, _ = make_env(tmp_path)
    configure_source(repositories)
    insert_transfer_row(store, "cancel-1", "canceled")
    entered = threading.Event()
    release = threading.Event()
    original_cleanup = transfers._cleanup_paths_for_row

    def slow_cleanup(row):
        entered.set()
        assert release.wait(5.0)
        return original_cleanup(row)

    transfers._cleanup_paths_for_row = slow_cleanup
    result: dict = {}

    def do_cancel():
        try:
            result["view"] = getattr(transfers, action)("cancel-1")
        except Exception as exc:  # noqa: BLE001
            result["error"] = exc

    worker = threading.Thread(target=do_cancel, daemon=True)
    worker.start()
    try:
        assert entered.wait(5.0)
        mid = get_task(store, "cancel-1")
        assert mid["state"] == "canceled"
        assert mid["cleanup_paths_json"] == "[]"
        assert mid["error"] == ""
        # 数据库条件全满足，仍必须被内存里的「取消进行中」拦住
        assert transfers.clear_transfers(["cancel-1"]) == {"removed": 0}
        assert TransferStore(store).get("cancel-1") is not None
        release.set()
        worker.join(timeout=5.0)
        assert "error" not in result
        assert transfers.clear_transfers(["cancel-1"]) == {"removed": 1}
        assert TransferStore(store).get("cancel-1") is None
    finally:
        release.set()
        transfers.stop()


def test_clear_history_after_real_download_keeps_install_and_file(tmp_path):
    transfers, apps, repositories, store, paths, _ = make_env(tmp_path)
    data = make_zip_bytes({"demo.exe": b"exe"})
    server = FakeFileServer(data)
    try:
        configure_source(repositories)
        transfers.start()
        view = transfers.start_download(
            {
                "source_id": "src",
                "app_key": "demo",
                "version": "1.0",
                "url": server.url("/demo_1.0.zip"),
            }
        )
        assert transfers.wait_idle(8.0)
        row = get_task(store, view["id"])
        assert row["state"] == "completed"
        install_id = row["install_id"]
        assert install_id

        assert transfers.clear_transfers([view["id"]]) == {"removed": 1}
        assert TransferStore(store).get(view["id"]) is None
        assert transfers.list_transfers() == {"tasks": []}
        # 安装记录与安装目录里的文件都还在
        app = apps.get_app(AppService.catalog_app_id("src", "demo"))
        install = next(item for item in app["installs"] if item["id"] == install_id)
        assert app["active_install_id"] == install_id
        install_dir = Path(install["install_path"])
        assert paths.apps.resolve() in install_dir.resolve().parents
        assert (install_dir / "demo.exe").is_file()
    finally:
        transfers.stop()
        server.stop()
