"""插件事务日志与启动期恢复（§5.5 / Task 1.5）断言。"""

from __future__ import annotations

import json
from pathlib import Path

from apphub.adapters.outbound.pluginhost.package_installer import PackageInstaller
from apphub.adapters.outbound.pluginhost.state_store import PluginsStateStore
from apphub.host.plugin_recovery import recover_plugin_operations


def make_plugin_dir(plugins_dir: Path, plugin_id: str, version: str = "1.0.0", *, broken: bool = False) -> Path:
    pkg = plugins_dir / f"{plugin_id}@{version}"
    (pkg / "web").mkdir(parents=True, exist_ok=True)
    (pkg / "web" / "index.mjs").write_text("export default {}\n", encoding="utf-8")
    if broken:
        (pkg / "manifest.json").write_text("{not valid json", encoding="utf-8")
    else:
        manifest = {
            "schema": 1,
            "id": plugin_id,
            "name": f"恢复测试 {plugin_id}",
            "version": version,
            "apiVersion": "1",
            "entries": {"web": "web/index.mjs"},
        }
        (pkg / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    return pkg


def setup_paths(tmp_path: Path):
    data_root = tmp_path / "data"
    plugins_dir = data_root / "plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    state_store = PluginsStateStore(data_root / "plugins-state.json")
    installer = PackageInstaller(plugins_dir, trash_dir=data_root / ".trash")
    ops_path = data_root / "plugin-ops.json"
    return data_root, plugins_dir, state_store, installer, ops_path


def write_ops(ops_path: Path, operations: list[dict]) -> None:
    ops_path.write_text(
        json.dumps({"version": 1, "operations": operations}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def read_ops(ops_path: Path) -> list[dict]:
    if not ops_path.is_file():
        return []
    return json.loads(ops_path.read_text(encoding="utf-8")).get("operations", [])


def test_recovery_cleans_staging_leftovers(tmp_path):
    _data, plugins_dir, state_store, installer, ops_path = setup_paths(tmp_path)
    staging = plugins_dir / ".staging-deadbeef"
    (staging / "web").mkdir(parents=True)
    (staging / "web" / "index.mjs").write_text("partial", encoding="utf-8")

    summary = recover_plugin_operations(ops_path, plugins_dir, state_store, installer)

    assert not staging.exists()
    assert ".staging-deadbeef" in summary["cleaned_staging"]
    assert summary["remaining"] == 0


def test_recovery_registers_copied_install_as_disabled(tmp_path):
    _data, plugins_dir, state_store, installer, ops_path = setup_paths(tmp_path)
    make_plugin_dir(plugins_dir, "test-recover", "1.0.0")
    write_ops(
        ops_path,
        [
            {
                "op_id": "op-1",
                "op": "install",
                "stage": "copied",
                "plugin_id": "test-recover",
                "dir_name": "test-recover@1.0.0",
                "origin": "manual",
            }
        ],
    )

    summary = recover_plugin_operations(ops_path, plugins_dir, state_store, installer)

    assert summary["registered"] == ["test-recover"]
    entry = state_store.plugin("test-recover")
    assert entry["enabled"] is False
    assert entry["origin"] == "manual"
    assert (plugins_dir / "test-recover@1.0.0").is_dir()
    assert read_ops(ops_path) == []
    assert summary["remaining"] == 0


def test_recovery_trashes_broken_install(tmp_path):
    data_root, plugins_dir, state_store, installer, ops_path = setup_paths(tmp_path)
    bad_dir = make_plugin_dir(plugins_dir, "test-broken", "1.0.0", broken=True)
    write_ops(
        ops_path,
        [
            {
                "op_id": "op-bad",
                "op": "install",
                "stage": "copied",
                "plugin_id": "test-broken",
                "dir_name": "test-broken@1.0.0",
            }
        ],
    )

    summary = recover_plugin_operations(ops_path, plugins_dir, state_store, installer)

    assert not bad_dir.exists()
    assert "test-broken@1.0.0" in summary["trashed"]
    trash_dir = data_root / ".trash"
    assert trash_dir.is_dir() and any(p.name.startswith("test-broken@1.0.0") for p in trash_dir.iterdir())
    assert "test-broken" not in state_store.get()["plugins"]
    assert read_ops(ops_path) == []


def test_recovery_restores_disposing_uninstall_to_disabled(tmp_path):
    _data, plugins_dir, state_store, installer, ops_path = setup_paths(tmp_path)
    pkg = make_plugin_dir(plugins_dir, "test-uninstall", "1.0.0")
    state_store.update(
        lambda state: state["plugins"].update(
            {
                "test-uninstall": {
                    "enabled": True,
                    "consent_digest": None,
                    "pinned": False,
                    "origin": "manual",
                    "install_refs": [],
                }
            }
        )
    )
    write_ops(
        ops_path,
        [
            {
                "op_id": "op-dispose",
                "op": "uninstall",
                "stage": "disposing",
                "plugin_id": "test-uninstall",
                "dir_name": "test-uninstall@1.0.0",
            }
        ],
    )

    summary = recover_plugin_operations(ops_path, plugins_dir, state_store, installer)

    assert pkg.is_dir(), "disposing 阶段中断应恢复目录而不是删除"
    assert state_store.plugin("test-uninstall")["enabled"] is False
    assert summary["restored"] == ["test-uninstall"]
    assert read_ops(ops_path) == []


def test_recovery_completes_disabled_uninstall_move_to_trash(tmp_path):
    data_root, plugins_dir, state_store, installer, ops_path = setup_paths(tmp_path)
    pkg = make_plugin_dir(plugins_dir, "test-remove", "1.0.0")
    state_store.update(
        lambda state: state["plugins"].update(
            {
                "test-remove": {
                    "enabled": False,
                    "consent_digest": None,
                    "pinned": False,
                    "origin": "manual",
                    "install_refs": [],
                }
            }
        )
    )
    write_ops(
        ops_path,
        [
            {
                "op_id": "op-move",
                "op": "uninstall",
                "stage": "disabled",
                "plugin_id": "test-remove",
                "dir_name": "test-remove@1.0.0",
            }
        ],
    )

    summary = recover_plugin_operations(ops_path, plugins_dir, state_store, installer)

    assert not pkg.exists()
    assert "test-remove@1.0.0" in summary["trashed"]
    trash = data_root / ".trash"
    assert any(p.name.startswith("test-remove@1.0.0") for p in trash.iterdir())
    assert "test-remove" not in state_store.get()["plugins"]
    assert read_ops(ops_path) == []


def test_recovery_keeps_pinned_plugin_on_uninstall(tmp_path):
    _data, plugins_dir, state_store, installer, ops_path = setup_paths(tmp_path)
    pkg = make_plugin_dir(plugins_dir, "test-pinned", "1.0.0")
    state_store.update(
        lambda state: state["plugins"].update(
            {
                "test-pinned": {
                    "enabled": False,
                    "consent_digest": None,
                    "pinned": True,
                    "origin": "manual",
                    "install_refs": [],
                }
            }
        )
    )
    write_ops(
        ops_path,
        [
            {
                "op_id": "op-pinned",
                "op": "uninstall",
                "stage": "disabled",
                "plugin_id": "test-pinned",
                "dir_name": "test-pinned@1.0.0",
            }
        ],
    )

    summary = recover_plugin_operations(ops_path, plugins_dir, state_store, installer)

    assert pkg.is_dir(), "pinned 插件不能被自动移入 .trash"
    entry = state_store.plugin("test-pinned")
    assert entry["pinned"] is True
    assert entry["enabled"] is False
    assert summary["restored"] == ["test-pinned"]
    assert read_ops(ops_path) == []
