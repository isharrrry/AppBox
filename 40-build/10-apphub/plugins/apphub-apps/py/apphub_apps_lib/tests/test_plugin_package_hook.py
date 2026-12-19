"""Task 7.2 插件侧挂钩：下载提交 / 导入 / 切版本 / 卸载都会通知 `PluginPackageBridge`。

这里用会记录调用的假桥验证接线与「桥异常不打断主流程」；
真实部署行为由壳侧 `src/apphub/host/tests/test_appbox_plugin_deploy.py` 覆盖。
"""

from __future__ import annotations

import hashlib
import io
import zipfile
from pathlib import Path

from apphub_apps_lib.apps.usecase import AppService
from apphub_apps_lib.deployments.usecase import DeploymentService
from apphub_apps_lib.outbound.app_paths import AppPaths
from apphub_apps_lib.outbound.credentials import Credentials
from apphub_apps_lib.outbound.sqlite_catalog.store import SqliteStore
from apphub_apps_lib.repositories.usecase import RepositoryService
from apphub_apps_lib.transfers.downloader import DownloadControl, DownloadOutcome
from apphub_apps_lib.transfers.storage import TransferStore
from apphub_apps_lib.transfers.usecase import TransferService


class FakeBridge:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []
        self.raise_on: set[str] = set()
        self.deploy_result: dict = {
            "state": "ok",
            "code": 0,
            "message": "ok",
            "plugins": [{"id": "demo-plugin", "state": "active"}],
        }
        self.results: dict[str, dict] = {}

    def _record(self, name: str, *args, **kwargs):
        self.calls.append((name, args, kwargs))
        if name in self.raise_on:
            raise RuntimeError(f"fake bridge {name} boom")

    def inspect_install(self, install_row, *args, **kwargs):
        self._record("inspect_install", install_row)
        return {"plugins": [], "source": "none"}

    def deploy_from_install(self, install_row, options=None):
        self._record("deploy_from_install", install_row, options)
        result = dict(self.deploy_result)
        install_id = str((install_row or {}).get("id") or "")
        if install_id:
            self.results[install_id] = result
        return result

    def on_version_activated(self, app_id, install_id):
        self._record("on_version_activated", app_id, install_id)
        return {"state": "ok", "plugins": []}

    def on_install_uninstalled(self, app_id, install_id):
        self._record("on_install_uninstalled", app_id, install_id)
        return {"uninstalled": []}

    def result_for_install(self, install_id):
        return self.results.get(str(install_id))

    def names(self) -> list[str]:
        return [name for name, _args, _kwargs in self.calls]


def make_env(tmp_path: Path, bridge: FakeBridge | None = None):
    store = SqliteStore(tmp_path / "apphub.sqlite3")
    credentials = Credentials(tmp_path / "config" / "credentials.json")
    paths = AppPaths(tmp_path / "data")
    apps = AppService(store, paths, plugin_bridge=bridge)
    repositories = RepositoryService(store, credentials, paths)
    transfers = TransferService(store, paths, apps, repositories, plugin_bridge=bridge)
    deployments = DeploymentService(store, paths, plugin_bridge=bridge)
    return apps, repositories, transfers, deployments, store, paths


def _zip_file(target: Path, files: dict[str, bytes]) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    target.write_bytes(buffer.getvalue())
    return target


def _configure_local_source(repositories, directory: Path) -> None:
    """让下载走本机目录源：不访问外网，<app_key>_<version>.zip 即包地址。"""
    repositories.update_settings(
        {
            "sources": [
                {
                    "id": "src",
                    "name": "本地测试源",
                    "url": str(directory),
                    "protocol": "appbox",
                    "token": "tok",
                    "is_public": False,
                    "enabled": True,
                }
            ]
        }
    )


def _commit_download(transfers, store, tmp_path: Path, *, task_id: str, app_key: str = "DemoApp") -> tuple[str, dict]:
    """直接驱动一次 `_commit_install`（绕过网络，只验证提交后的桥调用）。"""
    data = _zip_file(
        tmp_path / f"{task_id}.zip",
        {"run.py": b"print('demo')\n", "readme.txt": b"demo"},
    )
    raw = data.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    row = {
        "id": task_id,
        "source_id": "src",
        "app_key": app_key,
        "version": "1.0",
        "name": "下载演示",
        "url": str(data),
        "kind": "download",
        "state": "downloading",
        "part_path": str(tmp_path / f"{task_id}.part"),
        "target_path": str(data),
        "cleanup_paths": [],
    }
    TransferStore(store).insert(row)
    transfers._commit_install(
        task_id,
        row,
        data,
        digest,
        "",
        DownloadOutcome(status="completed", received=len(raw), total=len(raw)),
        DownloadControl(),
    )
    from apphub_apps_lib.transfers.storage import TransferStore as _TS

    updated = _TS(store).get(task_id) or {}
    return str(updated.get("install_id") or ""), updated


def test_commit_install_calls_bridge_and_merges_plugin_deploy(tmp_path):
    bridge = FakeBridge()
    _apps, _repos, transfers, _deployments, store, _paths = make_env(tmp_path, bridge)
    install_id, task_row = _commit_download(transfers, store, tmp_path, task_id="t1")
    assert task_row.get("state") == "completed"
    assert install_id
    assert "deploy_from_install" in bridge.names()
    deployed_row = next(args[0] for name, args, _kw in bridge.calls if name == "deploy_from_install")
    assert str(deployed_row.get("id")) == install_id
    assert str(deployed_row.get("install_path"))
    # 结果合并进传输视图
    view = transfers._view(task_row)
    assert view["plugin_deploy"]["state"] == "ok"
    assert transfers._plugin_deploy_for(install_id)["state"] == "ok"


def test_commit_install_bridge_exception_does_not_break_download(tmp_path):
    bridge = FakeBridge()
    bridge.raise_on.add("deploy_from_install")
    apps, _repos, transfers, _deployments, store, _paths = make_env(tmp_path, bridge)
    install_id, task_row = _commit_download(transfers, store, tmp_path, task_id="t2")
    assert task_row.get("state") == "completed", "桥异常不能把已完成下载标失败"
    assert install_id
    assert apps.get_install(install_id) is not None, "应用安装记录必须保留"


def test_import_and_activate_version_call_bridge(tmp_path):
    bridge = FakeBridge()
    apps, _repos, _transfers, _deployments, _store, _paths = make_env(tmp_path, bridge)
    source = tmp_path / "app-src"
    source.mkdir()
    (source / "run.py").write_text("print('x')\n", encoding="utf-8")
    imported = apps.import_app(
        {
            "path": str(source),
            "kind": "copy",
            "name": "钩子演示",
            "version": "1.0",
            "entry": "run.py",
        }
    )
    app_id = imported["app"]["id"]
    install_id = imported["install"]["id"]
    assert "on_version_activated" in bridge.names()
    assert bridge.calls[-1][1][:2] == (app_id, install_id)

    bridge.raise_on.add("on_version_activated")
    # 桥抛异常时切版本主流程仍成功返回最新应用视图
    view = apps.activate_version(app_id, install_id)
    assert view["id"] == app_id
    assert bridge.names().count("on_version_activated") == 2


def test_uninstall_calls_bridge_and_exception_is_isolated(tmp_path):
    bridge = FakeBridge()
    apps, _repos, _transfers, deployments, _store, _paths = make_env(tmp_path, bridge)
    source = tmp_path / "app-uninstall"
    source.mkdir()
    (source / "run.py").write_text("print('y')\n", encoding="utf-8")
    imported = apps.import_app(
        {
            "path": str(source),
            "kind": "copy",
            "name": "卸载演示",
            "version": "1.0",
            "entry": "run.py",
        }
    )
    app_id = imported["app"]["id"]
    install_id = imported["install"]["id"]
    bridge.raise_on.add("on_install_uninstalled")
    result = deployments.uninstall(app_id, install_id, stop_services=True)
    assert result["errors"] == []
    assert "on_install_uninstalled" in bridge.names()
    assert apps.get_install(install_id) is None


def test_start_download_deploy_plugins_false_passes_option_to_bridge(tmp_path):
    """下载确认弹窗取消勾选时：安装照常完成，但插件桥收到 {"deploy": False}。"""
    bridge = FakeBridge()
    _apps, repositories, transfers, _deployments, store, _paths = make_env(tmp_path, bridge)
    source_dir = tmp_path / "source"
    _zip_file(source_dir / "PluginApp_1.0.zip", {"run.py": b"print('pkg')\n"})
    _configure_local_source(repositories, source_dir)
    transfers.start()
    try:
        view = transfers.start_download(
            {
                "source_id": "src",
                "app_key": "PluginApp",
                "version": "1.0",
                "deploy_plugins": False,
            }
        )
        assert transfers.wait_idle(8.0)
        row = TransferStore(store).get(view["id"]) or {}
        assert row.get("state") == "completed"
        deploy_calls = [
            (args, kwargs)
            for name, args, kwargs in bridge.calls
            if name == "deploy_from_install"
        ]
        assert len(deploy_calls) == 1
        args, kwargs = deploy_calls[0]
        assert args[1] == {"deploy": False}
        assert kwargs == {}
    finally:
        transfers.stop()


def test_start_download_deploy_plugins_true_explicitly_overrides_disabled_default(tmp_path):
    """设置里默认关闭时，用户在确认弹窗主动勾选也必须传 {"deploy": True}。"""
    bridge = FakeBridge()
    _apps, repositories, transfers, _deployments, store, _paths = make_env(tmp_path, bridge)
    source_dir = tmp_path / "source-true"
    _zip_file(source_dir / "PluginApp_1.1.zip", {"run.py": b"print('pkg')\n"})
    _configure_local_source(repositories, source_dir)
    transfers.start()
    try:
        view = transfers.start_download(
            {
                "source_id": "src",
                "app_key": "PluginApp",
                "version": "1.1",
                "deploy_plugins": True,
            }
        )
        assert transfers.wait_idle(8.0)
        row = TransferStore(store).get(view["id"]) or {}
        assert row.get("state") == "completed"
        deploy_calls = [
            (args, kwargs)
            for name, args, kwargs in bridge.calls
            if name == "deploy_from_install"
        ]
        assert len(deploy_calls) == 1
        args, kwargs = deploy_calls[0]
        assert args[1] == {"deploy": True}
        assert kwargs == {}
    finally:
        transfers.stop()
