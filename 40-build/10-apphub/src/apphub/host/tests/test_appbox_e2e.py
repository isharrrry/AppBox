"""Task 7.3 后端端到端：裸壳 → 装 apphub-apps → AppBox 公开源 → 下载 → 插件自动部署启用。

全程本机 127.0.0.1 临时 HTTP 服务 + 临时数据目录，不访问外网、不依赖真实构建产物。
"""

from __future__ import annotations

import importlib.util
import io
import json
import shutil
import textwrap
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from apphub.adapters.outbound.pluginhost.module_loader import normalized_top_package
from apphub.host.settings import Settings
from apphub.host.shell_app import build_shell_runtime

REPO_ROOT = Path(__file__).resolve().parents[4]
APPS_PLUGIN_SRC = REPO_ROOT / "plugins" / "apphub-apps"
TOOL_PATH = REPO_ROOT / "tools" / "make_appbox_workspace.py"


def _load_workspace_tool():
    spec = importlib.util.spec_from_file_location("make_appbox_workspace", TOOL_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


WORKSPACE_TOOL = _load_workspace_tool()


# ------------------------------------------------------------------ 构造器


def _zip_bytes(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def _copy_plugin_tree(src_package_root: Path, dest: Path) -> None:
    """拷贝标准插件包（排除测试/缓存；若缺 web/index.mjs 写占位）。"""
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src_package_root / "manifest.json", dest / "manifest.json")
    src_py = src_package_root / "py"
    if src_py.is_dir():
        for path in src_py.rglob("*"):
            if not path.is_file():
                continue
            rel = path.relative_to(src_package_root)
            if any(part in ("__pycache__", "tests") for part in rel.parts):
                continue
            if path.name.endswith((".pyc", ".pyo")) or path.name == "conftest.py":
                continue
            if path.name.startswith("test_") and path.suffix == ".py":
                continue
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
    web_entry = dest / "web" / "index.mjs"
    if not web_entry.is_file():
        web_entry.parent.mkdir(parents=True, exist_ok=True)
        web_entry.write_text("export default {}\n", encoding="utf-8")


def build_apps_package(tmp_path: Path) -> tuple[Path, Path]:
    """把 `plugins/apphub-apps` 打成临时标准包目录，返回 (packages_dir, package_dir)。"""
    packages_dir = tmp_path / "built_packages"
    manifest = json.loads((APPS_PLUGIN_SRC / "manifest.json").read_text(encoding="utf-8"))
    pkg_dir = packages_dir / f"{manifest['id']}@{manifest['version']}"
    _copy_plugin_tree(APPS_PLUGIN_SRC, pkg_dir)
    return packages_dir, pkg_dir


def write_provider_package(
    packages_dir: Path,
    plugin_id: str,
    *,
    version: str = "1.0.0",
    activation: str = "startup",
    register_code: str | None = None,
) -> Path:
    pkg = packages_dir / f"{plugin_id}@{version}"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "web").mkdir(exist_ok=True)
    (pkg / "web" / "index.mjs").write_text("export default {}\n", encoding="utf-8")
    top = normalized_top_package(plugin_id)
    py_pkg = pkg / "py" / top
    py_pkg.mkdir(parents=True, exist_ok=True)
    (py_pkg / "__init__.py").write_text("", encoding="utf-8")
    (py_pkg / "plugin.py").write_text(
        register_code or "def register(ctx):\n    return None\n", encoding="utf-8"
    )
    manifest = {
        "schema": 1,
        "id": plugin_id,
        "name": f"端到端测试插件 {plugin_id}",
        "version": version,
        "apiVersion": "1",
        "activation": activation,
        "entries": {"python": f"py/{top}/plugin.py", "web": "web/index.mjs"},
        "permissions": [],
        "contributes": {},
    }
    (pkg / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return pkg


class StaticAppBoxServer:
    """本地回环旧 AppBox 源：`/ws/ConfigAppList.yml` 与 `/ws/<file>.zip`（支持 Range）。"""

    def __init__(self, root: Path) -> None:
        self.root = Path(root).resolve()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # noqa: D401 - 静音测试日志
                return

            def do_GET(self):  # noqa: N802
                raw = self.path.split("?", 1)[0]
                if not raw.startswith("/ws/"):
                    self._not_found()
                    return
                rel = raw[len("/ws/"):].replace("\\", "/")
                if not rel or ".." in rel.split("/"):
                    self._not_found()
                    return
                target = (outer.root / rel).resolve()
                try:
                    target.relative_to(outer.root)
                except ValueError:
                    self._not_found()
                    return
                if not target.is_file():
                    self._not_found()
                    return
                data = target.read_bytes()
                start, end, status = 0, len(data) - 1, 200
                rng = self.headers.get("Range") or ""
                if rng.startswith("bytes="):
                    spec = rng[len("bytes="):]
                    a, _, b = spec.partition("-")
                    try:
                        start = int(a) if a else 0
                        end = int(b) if b else len(data) - 1
                    except ValueError:
                        start, end = 0, len(data) - 1
                    if start >= len(data):
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{len(data)}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    end = min(end, len(data) - 1)
                    status = 206
                body = data[start:end + 1]
                self.send_response(status)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(len(body)))
                if status == 206:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
                self.end_headers()
                self.wfile.write(body)

            def _not_found(self):
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}/ws"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


def make_shell_runtime(tmp_path: Path, packages_dir: Path):
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    settings = Settings(
        config_path=tmp_path / "config" / "services.yaml",
        log_dir=tmp_path / "logs",
        repo_root=tmp_path,
        watchdog=False,
    )
    runtime = build_shell_runtime(
        settings=settings,
        data_root=tmp_path / "data",
        packages_dir=packages_dir,
        profile="bare",
        start_mcp=False,
        mount_web=False,
    )
    _LIVE_RUNTIMES.append(runtime)
    return runtime


_LIVE_RUNTIMES: list = []


@pytest.fixture(autouse=True)
def _shutdown_runtimes():
    """每个用例结束后关闭壳运行时，避免测试之间的 sys.modules 顶层包缓存互相污染。"""
    _LIVE_RUNTIMES.clear()
    yield
    while _LIVE_RUNTIMES:
        runtime = _LIVE_RUNTIMES.pop()
        try:
            runtime.shutdown()
        except Exception:  # noqa: BLE001
            pass


def wait_transfer(client: TestClient, task_id: str, timeout_s: float = 20.0) -> dict:
    deadline = time.time() + timeout_s
    last: dict = {}
    while time.time() < deadline:
        tasks = client.get("/api/transfers").json()["data"]["tasks"]
        last = next((item for item in tasks if item["id"] == task_id), {})
        if last.get("state") in ("completed", "failed", "canceled"):
            return last
        time.sleep(0.05)
    raise AssertionError(f"传输任务超时未结束：{last}")


def install_apps_and_unlock(client: TestClient, apps_pkg: Path, source_url: str) -> None:
    installed = client.post("/api/plugins/install", json={"dir_path": str(apps_pkg)}).json()
    assert installed["code"] == 0, installed
    assert installed["data"]["status"] == "active", installed
    saved = client.put(
        "/api/repositories/settings",
        json={
            "token": "local-token",
            "sources": [
                {
                    "id": "localsrc",
                    "name": "本地假源",
                    "url": source_url,
                    "protocol": "appbox",
                    "enabled": True,
                    "is_public": True,
                }
            ],
        },
    ).json()
    assert saved["code"] == 0, saved
    assert saved["data"]["unlocked"] is True
    refreshed = client.post("/api/repositories/refresh", json={}).json()
    assert refreshed["code"] == 0, refreshed


# ------------------------------------------------------------------ ① ② ④ ⑤


def test_empty_shell_then_apps_install_download_plugin_and_plain_app(tmp_path):
    packages_dir, apps_pkg = build_apps_package(tmp_path)
    rt = make_shell_runtime(tmp_path, packages_dir)

    # 准备 AppBox 工作区：一个含插件应用（官方 id apphub-notes）+ 一个普通 zip 应用
    plugin_packages = tmp_path / "provider_packages"
    write_provider_package(plugin_packages, "apphub-notes", activation="startup")
    workspace = tmp_path / "appbox_ws"
    WORKSPACE_TOOL.build_workspace(workspace, plugin_packages, ids=["apphub-notes"])
    # 普通 zip：无 apphub.yaml、无 format 标记
    plain_zip = workspace / "PlainApp_1.0.0.zip"
    plain_zip.write_bytes(_zip_bytes({"run.py": b"print('plain')\n", "readme.txt": b"hi"}))
    catalog_path = workspace / "ConfigAppList.yml"
    catalog = json.loads(json.dumps(WORKSPACE_TOOL.load_yaml(catalog_path.read_text(encoding="utf-8"))))
    catalog["AppList"].append(
        {
            "Name": "普通应用",
            "Uri": "PlainApp",
            "Version": "1.0.0",
            "InitFile": "",
            "AppItemTypeCode": 0,
            "Category": "普通",
            "Description": "不含插件的普通应用包",
            "Size": "1 KB",
            "AppHubPlugin": False,
        }
    )
    catalog_path.write_text(WORKSPACE_TOOL.dump_yaml(catalog), encoding="utf-8")

    with StaticAppBoxServer(workspace) as server, TestClient(rt.app) as client:
        # ① 空壳：官方槽直接回 200 envelope(6025)，绝不 307
        for path in ("/api/services", "/api/apps"):
            resp = client.get(path, follow_redirects=False)
            assert resp.status_code == 200, (path, resp.status_code)
            assert resp.history == [], (path, resp.history)
            assert resp.json()["code"] == 6025, (path, resp.json())
        plugins0 = client.get("/api/plugins").json()
        assert plugins0["code"] == 0 and plugins0["data"]["plugins"] == []

        # ② 装入 apphub-apps → 配公开源 → 拉目录 → 下载
        install_apps_and_unlock(client, apps_pkg, server.base_url)
        catalog_resp = client.get("/api/repositories").json()
        assert catalog_resp["code"] == 0, catalog_resp
        items = {item["app_key"]: item for item in catalog_resp["data"]["items"]}
        assert items["apphub-notes"]["plugin_hint"] is True
        assert items["PlainApp"]["plugin_hint"] is False

        started = client.post(
            "/api/transfers/download",
            json={
                "source_id": "localsrc",
                "app_key": "apphub-notes",
                "version": "1.0.0",
                "name": "含插件应用",
            },
        ).json()
        assert started["code"] == 0, started
        task_id = started["data"]["id"]
        task = wait_transfer(client, task_id)
        assert task["state"] == "completed", task
        install_id = task["install_id"]
        assert install_id
        # 包内插件自动部署并激活
        deploy = task.get("plugin_deploy")
        assert deploy and deploy["state"] == "ok", task
        assert deploy["plugins"][0]["id"] == "apphub-notes"
        assert deploy["plugins"][0]["state"] == "active"
        assert (Path(rt.host_paths["plugins_dir"]) / "apphub-notes@1.0.0" / "manifest.json").is_file()
        # 插件列表 active、来源 origin=app、引用 install_id
        plugins_payload = client.get("/api/plugins").json()["data"]
        notes = next(item for item in plugins_payload["plugins"] if item["id"] == "apphub-notes")
        assert notes["status"] == "active" and notes["origin"] == "app"
        state_entry = rt.plugin_runtime.state_store.get()["plugins"]["apphub-notes"]
        assert state_entry["install_refs"] == [install_id]
        assert state_entry["enabled"] is True
        # 应用列表与安装视图也合并 plugin_deploy
        apps_data = client.get("/api/apps").json()["data"]["apps"]
        app_entry = next(
            item
            for item in apps_data
            if any(install["id"] == install_id for install in item["installs"])
        )
        install_view = next(i for i in app_entry["installs"] if i["id"] == install_id)
        assert install_view["plugin_deploy"]["state"] == "ok"

        # ④ 重复下载幂等：复用同一任务/安装，不产生重复目录或重复引用
        again = client.post(
            "/api/transfers/download",
            json={
                "source_id": "localsrc",
                "app_key": "apphub-notes",
                "version": "1.0.0",
                "name": "含插件应用",
            },
        ).json()
        assert again["code"] == 0 and again["data"]["id"] == task_id
        task_again = wait_transfer(client, task_id)
        assert task_again["state"] == "completed"
        state_after = rt.plugin_runtime.state_store.get()["plugins"]["apphub-notes"]
        assert state_after["install_refs"] == [install_id]
        plugin_dirs = sorted(
            p.name for p in Path(rt.host_paths["plugins_dir"]).iterdir() if p.is_dir()
        )
        assert plugin_dirs.count("apphub-notes@1.0.0") == 1

        # ⑤ 普通 zip 行为不变：安装成功、plugin_deploy=none、不新增插件
        plain_started = client.post(
            "/api/transfers/download",
            json={
                "source_id": "localsrc",
                "app_key": "PlainApp",
                "version": "1.0.0",
                "name": "普通应用",
            },
        ).json()
        assert plain_started["code"] == 0, plain_started
        plain_task = wait_transfer(client, plain_started["data"]["id"])
        assert plain_task["state"] == "completed", plain_task
        assert plain_task["plugin_deploy"]["state"] == "none"
        assert plain_task["plugin_deploy"]["plugins"] == []
        plugin_dirs_after = sorted(
            p.name for p in Path(rt.host_paths["plugins_dir"]).iterdir() if p.is_dir()
        )
        assert plugin_dirs_after == sorted(["apphub-apps@1.0.0", "apphub-notes@1.0.0"])


# ------------------------------------------------------------------ ③ on-demand 并发

ON_DEMAND_CODE = textwrap.dedent(
    """
    from pathlib import Path

    def register(ctx):
        counter = Path(ctx.host_paths["data_root"]) / "ondemand-register.txt"
        with counter.open("a", encoding="utf-8") as fh:
            fh.write(ctx.plugin_id + "\\n")

        def ping(args):
            return "pong"

        ctx.register_capability(
            {"object": "demo", "action": "ping", "title": "ping", "description": "ping", "dangerous": False},
            ping,
        )
        return None
    """
)


def test_on_demand_bundle_plugin_registers_once_under_concurrency(tmp_path):
    packages_dir, apps_pkg = build_apps_package(tmp_path)
    rt = make_shell_runtime(tmp_path, packages_dir)
    plugin_packages = tmp_path / "provider_packages"
    # 用官方 id 免 consent，聚焦 on-demand 激活语义
    write_provider_package(
        plugin_packages,
        "apphub-resource",
        activation="on-demand",
        register_code=ON_DEMAND_CODE,
    )
    workspace = tmp_path / "appbox_ws"
    result = WORKSPACE_TOOL.build_workspace(workspace, plugin_packages, ids=["apphub-resource"])
    assert result["items"][0]["uri"] == "apphub-resource"

    with StaticAppBoxServer(workspace) as server, TestClient(rt.app) as client:
        install_apps_and_unlock(client, apps_pkg, server.base_url)
        started = client.post(
            "/api/transfers/download",
            json={
                "source_id": "localsrc",
                "app_key": "apphub-resource",
                "version": "1.0.0",
                "name": "按需插件应用",
            },
        ).json()
        assert started["code"] == 0, started
        task = wait_transfer(client, started["data"]["id"])
        assert task["state"] == "completed", task
        assert task["plugin_deploy"]["state"] == "ok"
        assert task["plugin_deploy"]["plugins"][0]["state"] == "inactive"

        plugin = rt.plugin_runtime.get_plugin("apphub-resource")
        assert plugin["status"] == "inactive" and plugin["activation"] == "on-demand"
        counter = tmp_path / "data" / "ondemand-register.txt"
        assert not counter.exists(), "部署启用后、首次请求前 register 计数必须为 0"

        # 10 并发 ensure_active：全部成功且 register 恰一次
        barrier = threading.Barrier(10)
        errors: list[BaseException] = []

        def worker():
            try:
                barrier.wait(timeout=5)
                rt.plugin_runtime.ensure_active("apphub-resource")
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(10)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        assert errors == [], errors
        assert counter.read_text(encoding="utf-8").splitlines() == ["apphub-resource"]
        assert rt.plugin_runtime.plugin_state("apphub-resource") == "active"

        # 能力端点可调用
        invoked = client.post(
            "/api/capabilities/invoke",
            json={"fqn": "apphub:apphub-resource:demo.ping", "args": {}},
        ).json()
        assert invoked["code"] == 0 and invoked["data"] == "pong"


# ------------------------------------------------------------------ ⑥ 坏插件不影响壳


def test_bad_bundled_plugin_marks_error_without_breaking_shell(tmp_path):
    packages_dir, apps_pkg = build_apps_package(tmp_path)
    rt = make_shell_runtime(tmp_path, packages_dir)
    workspace = tmp_path / "appbox_bad"
    workspace.mkdir(parents=True, exist_ok=True)
    bad_zip = workspace / "BadApp_1.0.0.zip"
    bad_zip.write_bytes(
        _zip_bytes(
            {
                "run.py": b"print('still installed')\n",
                "apphub.yaml": (
                    "schemaVersion: 1\n"
                    "appId: BadApp\n"
                    "version: '1.0.0'\n"
                    "plugins:\n"
                    "  - path: bundle\n"
                ).encode("utf-8"),
                "bundle/manifest.json": b"{broken-json",
                "bundle/web/index.mjs": b"export default {}\n",
            }
        )
    )
    catalog_text = (
        "AppList:\n"
        "  - Name: 坏插件应用\n"
        "    Uri: BadApp\n"
        "    Version: '1.0.0'\n"
        "    InitFile: ''\n"
        "    AppItemTypeCode: 0\n"
        "    Category: apphub插件\n"
        "    Description: 含损坏插件清单的应用\n"
        "    Size: 1 KB\n"
        "    AppHubPlugin: true\n"
    )
    (workspace / "ConfigAppList.yml").write_text(catalog_text, encoding="utf-8")

    with StaticAppBoxServer(workspace) as server, TestClient(rt.app) as client:
        install_apps_and_unlock(client, apps_pkg, server.base_url)
        started = client.post(
            "/api/transfers/download",
            json={
                "source_id": "localsrc",
                "app_key": "BadApp",
                "version": "1.0.0",
                "name": "坏插件应用",
            },
        ).json()
        assert started["code"] == 0, started
        task = wait_transfer(client, started["data"]["id"])
        assert task["state"] == "completed", task
        deploy = task["plugin_deploy"]
        assert deploy["state"] == "failed", deploy
        assert deploy["code"] == 6033
        # 应用安装保留，壳与其它接口正常
        apps_data = client.get("/api/apps").json()["data"]["apps"]
        assert any(
            install["id"] == task["install_id"]
            for app in apps_data
            for install in app["installs"]
        )
        health = client.get("/api/health").json()
        assert health["code"] == 0
        plugins_payload = client.get("/api/plugins").json()
        assert plugins_payload["code"] == 0
        assert all(
            item["id"] != "test-bad-plugin" for item in plugins_payload["data"]["plugins"]
        )
        services_resp = client.get("/api/services")
        assert services_resp.status_code == 200 and services_resp.json()["code"] == 6025
