"""部署用例：augment_config 合并/幂等、加入与冲突回滚、解绑、卸载与用户数据保留。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import pytest

from apphub_apps_lib.outbound import package_io
from apphub_apps_lib.outbound.app_paths import AppPaths
from apphub_apps_lib.outbound.sqlite_catalog.deployment_store import DeploymentStore
from apphub_apps_lib.outbound.sqlite_catalog.store import SqliteStore
from apphub_apps_lib.deployments.usecase import DeploymentService
from apphub.application.shared.errors import (
    CODE_DEPLOY_CONFLICT,
    CODE_NOT_FOUND,
    CODE_NOT_RUNNING,
    CODE_STOP_FAILED,
    AppError,
)
from apphub.application.shared.models import ModeSpec, ServiceSpec
from apphub.plugin_sdk import CODE_PLUGIN_NOT_ENABLED, ResourceReportConfig


@dataclass
class ConsoleConfig:
    """迁入测试用的最小配置对象。

    原测试 import 了 `apphub.application.services.config.ConsoleConfig`；
    插件包只允许 import 标准库 / fastapi / pydantic / plugin_sdk / shared，
    这里用同形状 dataclass 替代（`augment_config` 只读写 services/warnings）。
    """

    repo_root: Path
    services: tuple = ()
    tick_interval_s: float = 3.0
    warnings: tuple = ()
    resource_report: ResourceReportConfig | None = None


def make_manual_spec(service_id: str) -> ServiceSpec:
    return ServiceSpec(
        id=service_id,
        label="手工条目",
        group="手工",
        note="",
        modes={
            "run": ModeSpec(
                key="run",
                label="运行",
                cwd=".",
                cmd="echo hi",
            )
        },
        default_mode="run",
    )


def make_config(*service_ids: str) -> ConsoleConfig:
    return ConsoleConfig(
        repo_root=Path("C:/repo"),
        services=tuple(make_manual_spec(sid) for sid in service_ids),
        tick_interval_s=3.0,
        warnings=("基线告警",),
        resource_report=ResourceReportConfig(),
    )


def write_bundle(root: Path, *, services: str, app_id: str = "demo", version: str = "1.0.0") -> Path:
    (root / "bin").mkdir(parents=True, exist_ok=True)
    (root / "bin" / "demo.exe").write_bytes(b"MZ binary")
    (root / "apphub.yaml").write_text(
        f"""\
schemaVersion: 1
appId: {app_id}
version: "{version}"
services:
{services}
""",
        encoding="utf-8",
    )
    return root


ONE_SERVICE = """\
  - id: api
    label: Demo API
    group: 应用服务
    default_mode: run
    modes:
      run:
        executable: bin/demo.exe
        args: ["--port", "8080"]
        ports: [8080]
"""

TWO_SERVICES = ONE_SERVICE + """\
  - id: worker
    label: Demo Worker
    modes:
      run:
        executable: bin/demo.exe
"""


def insert_install(
    store: SqliteStore,
    install_id: str,
    app_id: str,
    path: Path,
    *,
    version: str = "1.0.0",
    kind: str = "managed",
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
            f"{app_id} 应用",
            kind,
            str(path),
            "",
            "工具",
            "演示",
            manifest_json,
            1.0,
            1.0,
        ),
    )


class FakeSupervisor:
    def __init__(self, specs=(), running=()):
        self._specs = list(specs)
        self.running = set(running)
        self.stopped: list[str] = []
        self.fail_stop: set[str] = set()

    def services(self):
        return tuple(self._specs)

    def service(self, service_id: str):
        if service_id in self.running:
            return {"id": service_id, "status": "running", "pid": 4321}
        return {"id": service_id, "status": "stopped", "pid": None}

    def stop(self, service_id: str):
        if service_id in self.fail_stop:
            raise AppError(CODE_STOP_FAILED, f"{service_id} 停不下来")
        if service_id not in self.running:
            raise AppError(CODE_NOT_RUNNING, f"{service_id} 没在运行")
        self.stopped.append(service_id)
        self.running.discard(service_id)
        return {"id": service_id, "status": "stopped", "pid": None}


@pytest.fixture()
def env(tmp_path):
    store = SqliteStore(tmp_path / "apphub.sqlite3")
    paths = AppPaths(tmp_path / "data")
    bundle = write_bundle(tmp_path / "install" / "demo", services=TWO_SERVICES)
    insert_install(store, "inst-1", "demo", bundle)
    reload_calls: list[int] = []

    def reload_config():
        reload_calls.append(1)
        return None

    supervisor = FakeSupervisor()
    service = DeploymentService(
        store,
        paths,
        reload_config=reload_config,
        supervisor=supervisor,
    )
    return service, store, bundle, supervisor, reload_calls, paths


def test_augment_config_merges_managed_and_is_idempotent(env):
    service, store, bundle, supervisor, _, _ = env
    result = service.add("demo", "inst-1", ["api", "worker"])
    assert result["added"] == ["app-demo-api", "app-demo-worker"]
    assert result["conflicts"] == []

    config = make_config("manual")
    first = service.augment_config(config)
    ids = [spec.id for spec in first.services]
    assert ids == ["manual", "app-demo-api", "app-demo-worker"]
    managed = {spec.id: spec for spec in first.services}
    assert managed["app-demo-api"].managed_by_app == "demo"
    assert managed["app-demo-api"].managed_install_id == "inst-1"
    assert managed["app-demo-api"].modes["run"].executable.endswith("demo.exe")
    assert managed["manual"].managed_by_app == ""

    second = service.augment_config(first)
    assert [spec.id for spec in second.services] == ids
    assert second.warnings == first.warnings
    assert len(list(second.services)) == 3


def test_augment_config_keeps_manual_on_id_conflict_with_warning(env):
    service, store, bundle, supervisor, _, _ = env
    service.add("demo", "inst-1", ["api"])
    config = make_config("app-demo-api")
    merged = service.augment_config(config)
    assert [spec.id for spec in merged.services] == ["app-demo-api"]
    kept = merged.services[0]
    assert kept.managed_by_app == ""
    assert kept.label == "手工条目"
    assert any("冲突" in warning for warning in merged.warnings)
    # 重复调用不再重复追加同一条告警
    again = service.augment_config(merged)
    assert list(again.warnings) == list(merged.warnings)


def test_preview_reports_available_conflict_and_invalid(tmp_path):
    store = SqliteStore(tmp_path / "apphub.sqlite3")
    bundle = write_bundle(
        tmp_path / "install" / "demo",
        services="""\
  - id: api
    modes:
      run: {executable: bin/demo.exe}
  - id: broken
    modes:
      run: {executable: bin/missing.exe}
""",
    )
    insert_install(store, "inst-1", "demo", bundle)
    supervisor = FakeSupervisor(specs=[make_manual_spec("app-demo-api")])
    service = DeploymentService(store, AppPaths(tmp_path / "data"), supervisor=supervisor)

    preview = service.preview("demo", "inst-1")
    assert preview["bundle"]["present"] is True
    assert preview["bundle"]["error"] == ""
    by_id = {item["bundle_service_id"]: item for item in preview["services"]}
    assert by_id["api"]["status"] == "conflict"
    assert "冲突" in by_id["api"]["reason"]
    assert by_id["broken"]["status"] == "invalid"
    assert "入口文件不存在" in by_id["broken"]["reason"]
    assert all(item["bound"] is False for item in preview["services"])


def test_add_group_conflict_writes_nothing(env):
    service, store, bundle, supervisor, reload_calls, _ = env
    # 另一个安装先绑定了 worker
    other_root = write_bundle(tmp_path_bundle := bundle.parent / "other", services=TWO_SERVICES)
    insert_install(store, "inst-2", "demo", other_root)
    service.add("demo", "inst-2", ["worker"])
    reload_calls.clear()

    result = service.add("demo", "inst-1", ["api", "worker"])
    assert result["added"] == []
    assert any(item["bundle_service_id"] == "worker" for item in result["conflicts"])
    assert store.query_one("SELECT * FROM bindings WHERE service_id = ?", ("app-demo-api",)) is None
    assert reload_calls == []


def test_add_reload_failure_rolls_back_bindings(tmp_path):
    store = SqliteStore(tmp_path / "apphub.sqlite3")
    bundle = write_bundle(tmp_path / "install" / "demo", services=ONE_SERVICE)
    insert_install(store, "inst-1", "demo", bundle)

    def broken_reload():
        raise RuntimeError("重载炸了")

    service = DeploymentService(
        store, AppPaths(tmp_path / "data"), reload_config=broken_reload
    )
    with pytest.raises(AppError) as info:
        service.add("demo", "inst-1", ["api"])
    assert info.value.code == CODE_DEPLOY_CONFLICT
    assert store.query("SELECT * FROM bindings") == []


def test_add_is_idempotent_for_bound_service(env):
    service, store, bundle, supervisor, reload_calls, _ = env
    first = service.add("demo", "inst-1", ["api"])
    assert first["added"] == ["app-demo-api"]
    calls = len(reload_calls)
    second = service.add("demo", "inst-1", ["api"])
    assert second["added"] == []
    assert second["skipped"] == ["app-demo-api"]
    assert len(reload_calls) == calls


def test_remove_stops_running_service_and_deletes_binding(env):
    service, store, bundle, supervisor, reload_calls, _ = env
    service.add("demo", "inst-1", ["api"])
    supervisor.running.add("app-demo-api")
    service.remove("demo", "inst-1", "api")
    assert supervisor.stopped == ["app-demo-api"]
    assert store.query_one("SELECT * FROM bindings WHERE service_id = ?", ("app-demo-api",)) is None
    assert len(reload_calls) >= 2


def test_remove_when_not_running_reports_false(env):
    service, store, bundle, supervisor, _, _ = env
    service.add("demo", "inst-1", ["api"])
    result = service.remove("demo", "inst-1", "api")
    assert result == {"removed": True, "stopped": False}
    assert supervisor.stopped == []


def test_remove_unknown_binding_raises_not_found(env):
    service, *_ = env
    with pytest.raises(AppError) as info:
        service.remove("demo", "inst-1", "api")
    assert info.value.code == CODE_NOT_FOUND


def test_uninstall_preview_and_uninstall_managed_keeps_user_data(tmp_path):
    store = SqliteStore(tmp_path / "apphub.sqlite3")
    paths = AppPaths(tmp_path / "data")
    root = write_bundle(tmp_path / "install" / "portable", services=ONE_SERVICE)
    (root / "config.ini").write_text("mode=original", encoding="utf-8")
    program_sha = package_io.sha256_file(root / "bin" / "demo.exe")
    config_sha = package_io.sha256_file(root / "config.ini")
    manifest_sha = package_io.sha256_file(root / "apphub.yaml")
    manifest = json.dumps(
        {
            "files": {
                "bin/demo.exe": program_sha,
                "config.ini": config_sha,
                "apphub.yaml": manifest_sha,
            }
        }
    )
    insert_install(store, "inst-1", "demo", root, manifest_json=manifest)
    # 安装后用户修改自带配置 + 新增数据库文件
    (root / "config.ini").write_text("mode=user-changed", encoding="utf-8")
    (root / "data.db").write_bytes(b"user data")
    supervisor = FakeSupervisor(running={"app-demo-api"})
    service = DeploymentService(store, paths, supervisor=supervisor)
    service.add("demo", "inst-1", ["api"])

    preview = service.uninstall_preview("demo", "inst-1")
    assert preview["kind"] == "managed"
    assert preview["files"] == ["apphub.yaml", "bin/demo.exe"]
    assert sorted(preview["kept_user_data"]) == ["config.ini", "data.db"]
    assert preview["services"][0]["service_id"] == "app-demo-api"
    assert preview["services"][0]["running"] is True
    assert preview["services"][0]["label"] == "Demo API"

    result = service.uninstall("demo", "inst-1")
    assert result["removed_services"] == ["app-demo-api"]
    assert result["removed_files"] == 2
    assert sorted(result["kept_user_data"]) == ["config.ini", "data.db"]
    assert result["errors"] == []
    assert not (root / "bin" / "demo.exe").exists()
    assert (root / "config.ini").read_text(encoding="utf-8") == "mode=user-changed"
    assert (root / "data.db").read_bytes() == b"user data"
    assert supervisor.stopped == ["app-demo-api"]
    assert store.query_one("SELECT * FROM installs WHERE id = ?", ("inst-1",)) is None
    assert store.query("SELECT * FROM bindings") == []


def test_uninstall_remove_user_data_true_deletes_everything(tmp_path):
    store = SqliteStore(tmp_path / "apphub.sqlite3")
    root = write_bundle(tmp_path / "install" / "portable", services=ONE_SERVICE)
    manifest = json.dumps(
        {
            "files": {
                "bin/demo.exe": package_io.sha256_file(root / "bin" / "demo.exe"),
                "apphub.yaml": package_io.sha256_file(root / "apphub.yaml"),
            }
        }
    )
    insert_install(store, "inst-1", "demo", root, manifest_json=manifest)
    (root / "data.db").write_bytes(b"user data")
    # 旧测试没有服务回调；补一个空重载回调保持「加绑成功」语义（新口径下
    # 既无控制端口也无旧回调时 add 应回 6025，由下方专门用例覆盖）。
    service = DeploymentService(
        store, AppPaths(tmp_path / "data"), reload_config=lambda: None
    )

    result = service.uninstall("demo", "inst-1", remove_user_data=True)
    # 程序文件（bin/demo.exe、apphub.yaml）+ 用户数据（data.db）全部删除
    assert result["removed_files"] == 3
    assert result["kept_user_data"] == []
    assert not root.exists()


def test_uninstall_reference_never_deletes_source_files(tmp_path):
    store = SqliteStore(tmp_path / "apphub.sqlite3")
    source = tmp_path / "source-app"
    source.mkdir()
    (source / "app.exe").write_bytes(b"source")
    insert_install(store, "inst-ref", "demo", source, kind="reference")
    service = DeploymentService(store, AppPaths(tmp_path / "data"))

    preview = service.uninstall_preview("demo", "inst-ref")
    assert preview["kind"] == "reference"
    assert preview["files"] == []
    assert preview["kept_user_data"] == []

    result = service.uninstall("demo", "inst-ref", remove_files=True, remove_user_data=True)
    assert result["removed_files"] == 0
    assert (source / "app.exe").read_bytes() == b"source"
    assert store.query_one("SELECT * FROM installs WHERE id = ?", ("inst-ref",)) is None


def test_uninstall_stop_failure_aborts_and_keeps_binding(tmp_path):
    store = SqliteStore(tmp_path / "apphub.sqlite3")
    root = write_bundle(tmp_path / "install" / "portable", services=ONE_SERVICE)
    manifest = json.dumps(
        {"files": {"bin/demo.exe": package_io.sha256_file(root / "bin" / "demo.exe")}}
    )
    insert_install(store, "inst-1", "demo", root, manifest_json=manifest)
    supervisor = FakeSupervisor(running={"app-demo-api"})
    supervisor.fail_stop.add("app-demo-api")
    service = DeploymentService(store, AppPaths(tmp_path / "data"), supervisor=supervisor)
    service.add("demo", "inst-1", ["api"])

    result = service.uninstall("demo", "inst-1")
    assert result["removed_services"] == []
    assert result["removed_files"] == 0
    assert result["errors"]
    assert store.query_one("SELECT * FROM bindings WHERE service_id = ?", ("app-demo-api",))
    assert (root / "bin" / "demo.exe").exists()
    assert store.query_one("SELECT * FROM installs WHERE id = ?", ("inst-1",))


def test_uninstall_reload_failure_restores_bindings(tmp_path):
    store = SqliteStore(tmp_path / "apphub.sqlite3")
    root = write_bundle(tmp_path / "install" / "portable", services=ONE_SERVICE)
    insert_install(store, "inst-1", "demo", root)

    def broken_reload():
        raise RuntimeError("reload failed")

    service = DeploymentService(
        store, AppPaths(tmp_path / "data"), reload_config=broken_reload
    )
    # 先直接写绑定（绕过会失败的 reload）
    dstore = DeploymentStore(store)
    dstore.insert_binding(
        {
            "service_id": "app-demo-api",
            "install_id": "inst-1",
            "app_id": "demo",
            "bundle_service_id": "api",
            "definition_fingerprint": "f",
            "mode": "run",
            "created_at": 1.0,
            "updated_at": 1.0,
        }
    )
    result = service.uninstall("demo", "inst-1", stop_services=False)
    assert result["removed_services"] == []
    assert result["errors"]
    assert store.query_one("SELECT * FROM bindings WHERE service_id = ?", ("app-demo-api",))
    assert (root / "bin" / "demo.exe").exists()
def test_same_install_preview_is_not_conflict_when_record_app_id_differs(tmp_path):
    store = SqliteStore(tmp_path / "apphub.sqlite3")
    bundle = write_bundle(tmp_path / "install" / "local-name", services=ONE_SERVICE, app_id="demo-ping")
    insert_install(store, "inst-x", "demo-local-name", bundle)
    service = DeploymentService(
        store, AppPaths(tmp_path / "data"), reload_config=lambda: None
    )
    added = service.add("demo-local-name", "inst-x", ["api"])
    assert added["added"] == ["app-demo-ping-api"]
    preview = service.preview("demo-local-name", "inst-x")
    api = next(item for item in preview["services"] if item["bundle_service_id"] == "api")
    assert api["bound"] is True
    assert api["status"] == "available", "同一安装重复预览不能误报冲突"


def test_uninstall_removes_empty_app_row_and_marks_operation_done(env):
    service, store, bundle, supervisor, _, _ = env
    store.execute(
        "INSERT INTO apps(id, name, category, description, icon, created_at, updated_at) "
        "VALUES ('demo', 'Demo', '工具', '', '', 1, 1)"
    )
    manifest = json.dumps(
        {
            "files": {
                "bin/demo.exe": package_io.sha256_file(bundle / "bin" / "demo.exe"),
                "apphub.yaml": package_io.sha256_file(bundle / "apphub.yaml"),
            }
        }
    )
    store.execute("UPDATE installs SET manifest_json = ? WHERE id = 'inst-1'", (manifest,))
    service.add("demo", "inst-1", ["api"])
    result = service.uninstall("demo", "inst-1")
    assert result["errors"] == []
    assert store.query_one("SELECT * FROM apps WHERE id = 'demo'") is None
    ops = store.query("SELECT * FROM operations WHERE kind = 'uninstall'")
    assert ops and ops[-1]["state"] == "done"


def test_recover_operations_resumes_interrupted_uninstall(tmp_path):
    store = SqliteStore(tmp_path / "apphub.sqlite3")
    root = write_bundle(tmp_path / "install" / "portable", services=ONE_SERVICE)
    manifest = json.dumps(
        {
            "files": {
                "bin/demo.exe": package_io.sha256_file(root / "bin" / "demo.exe"),
                "apphub.yaml": package_io.sha256_file(root / "apphub.yaml"),
            }
        }
    )
    insert_install(store, "inst-1", "demo", root, manifest_json=manifest)
    store.execute(
        "INSERT INTO apps(id, name, category, description, icon, created_at, updated_at) "
        "VALUES ('demo', 'Demo', '工具', '', '', 1, 1)"
    )
    (root / "data.db").write_bytes(b"user data")
    supervisor = FakeSupervisor()
    service = DeploymentService(store, AppPaths(tmp_path / "data"), supervisor=supervisor)
    service.add("demo", "inst-1", ["api"])
    store.execute(
        "INSERT INTO operations(id, kind, state, payload_json, error, created_at, updated_at) "
        "VALUES (?, 'uninstall', 'cleaning', ?, '', 1, 1)",
        (
            "op-1",
            json.dumps(
                {
                    "app_id": "demo",
                    "install_id": "inst-1",
                    "stop_services": True,
                    "remove_files": True,
                    "remove_user_data": False,
                }
            ),
        ),
    )
    results = service.recover_operations()
    assert results == [{"id": "op-1", "state": "done", "resumed": True, "errors": []}]
    assert store.query_one("SELECT * FROM installs WHERE id = 'inst-1'") is None
    assert store.query("SELECT * FROM bindings") == []
    assert (root / "data.db").read_bytes() == b"user data"
    assert store.query_one("SELECT * FROM operations WHERE id = 'op-1'")["state"] == "done"


# ---------------------------------------------------------------- 端口反转（Task 6.2）


class FakeServiceControl:
    """`ServiceControlPort` 替身：记录调用顺序，可编程运行态与失败。"""

    def __init__(self, running=()):
        self.running = set(running)
        self.calls: list[tuple] = []
        self.fail_reload = False
        self.stop_return_running = False
        self.current_specs_value = []

    def stop(self, service_id: str) -> dict:
        self.calls.append(("stop", service_id))
        self.running.discard(service_id)
        if self.stop_return_running:
            return {"id": service_id, "status": "running"}
        return {"id": service_id, "status": "stopped"}

    def is_running(self, service_id: str) -> bool:
        self.calls.append(("is_running", service_id))
        return service_id in self.running

    def reload_from_overlay(self) -> dict:
        self.calls.append(("reload_from_overlay",))
        if self.fail_reload:
            raise AppError(CODE_PLUGIN_NOT_ENABLED, "服务插件未启用")
        return {"reloaded": True}

    def current_specs(self):
        return list(self.current_specs_value)


def test_add_without_service_control_returns_6025_and_preview_still_works(tmp_path):
    store = SqliteStore(tmp_path / "apphub.sqlite3")
    paths = AppPaths(tmp_path / "data")
    bundle = write_bundle(tmp_path / "install" / "demo", services=ONE_SERVICE)
    insert_install(store, "inst-1", "demo", bundle)
    service = DeploymentService(store, paths)

    preview = service.preview("demo", "inst-1")
    assert preview["bundle"]["present"] is True
    assert preview["services"][0]["status"] == "available"

    with pytest.raises(AppError) as info:
        service.add("demo", "inst-1", ["api"])
    assert info.value.code == CODE_PLUGIN_NOT_ENABLED
    assert store.query("SELECT * FROM bindings") == []


def test_service_control_drives_stop_reload_and_is_running(tmp_path):
    store = SqliteStore(tmp_path / "apphub.sqlite3")
    paths = AppPaths(tmp_path / "data")
    bundle = write_bundle(tmp_path / "install" / "demo", services=ONE_SERVICE)
    insert_install(store, "inst-1", "demo", bundle, manifest_json="")
    control = FakeServiceControl(running={"app-demo-api"})
    service = DeploymentService(store, paths, service_control=control)

    added = service.add("demo", "inst-1", ["api"])
    assert added["added"] == ["app-demo-api"]
    assert ("reload_from_overlay",) in control.calls

    # uninstall_preview 的 running 状态来自控制端口 is_running
    preview = service.uninstall_preview("demo", "inst-1")
    assert preview["services"][0]["running"] is True

    control.calls.clear()
    removed = service.remove("demo", "inst-1", "api")
    assert removed == {"removed": True, "stopped": True}
    assert control.calls == [("stop", "app-demo-api"), ("reload_from_overlay",)]
    assert store.query("SELECT * FROM bindings") == []


def test_service_control_reload_failure_rolls_back_and_keeps_6025(tmp_path):
    store = SqliteStore(tmp_path / "apphub.sqlite3")
    bundle = write_bundle(tmp_path / "install" / "demo", services=ONE_SERVICE)
    insert_install(store, "inst-1", "demo", bundle)
    control = FakeServiceControl()
    control.fail_reload = True
    service = DeploymentService(store, AppPaths(tmp_path / "data"), service_control=control)

    with pytest.raises(AppError) as info:
        service.add("demo", "inst-1", ["api"])
    assert info.value.code == CODE_PLUGIN_NOT_ENABLED
    assert store.query("SELECT * FROM bindings") == []


def test_service_control_stop_still_running_reports_false(tmp_path):
    store = SqliteStore(tmp_path / "apphub.sqlite3")
    bundle = write_bundle(tmp_path / "install" / "demo", services=ONE_SERVICE)
    insert_install(store, "inst-1", "demo", bundle)
    control = FakeServiceControl(running={"app-demo-api"})
    control.stop_return_running = True
    service = DeploymentService(store, AppPaths(tmp_path / "data"), service_control=control)
    service.add("demo", "inst-1", ["api"])

    result = service.remove("demo", "inst-1", "api")
    assert result == {"removed": True, "stopped": False}
