"""Task 7.2：真实 `PluginPackageBridgeImpl` + `PluginRuntime` 的部署/确认/切版本/卸载断言。

全部在 tmp_path 内构造真实插件包与真实应用安装目录，不访问外网、不碰真实 data。
"""

from __future__ import annotations

import json
import shutil
import sys
import threading
import time
import textwrap
from pathlib import Path

import pytest

from apphub.adapters.outbound.pluginhost.module_loader import normalized_top_package
from apphub.adapters.outbound.pluginhost.package_installer import package_digest
from apphub.host.plugin_packages import PluginPackageBridgeImpl
from apphub.host.plugin_runtime import PluginRuntime


# ------------------------------------------------------------------ 构造器


_LIVE_RUNTIMES: list[PluginRuntime] = []


@pytest.fixture(autouse=True)
def _shutdown_runtimes():
    """每个用例结束后关闭 runtime，清掉 Python 顶层包模块，避免跨用例污染 sys.modules。"""
    _LIVE_RUNTIMES.clear()
    yield
    while _LIVE_RUNTIMES:
        runtime = _LIVE_RUNTIMES.pop()
        try:
            runtime.shutdown()
        except Exception:  # noqa: BLE001
            pass


def make_runtime(tmp_path: Path) -> tuple[PluginRuntime, PluginPackageBridgeImpl, Path]:
    config_dir = tmp_path / "config"
    data_root = tmp_path / "data"
    plugins_dir = data_root / "plugins"
    packages_dir = tmp_path / "packages"
    for directory in (config_dir, data_root, plugins_dir, packages_dir):
        directory.mkdir(parents=True, exist_ok=True)
    host_paths = {
        "config_dir": str(config_dir),
        "data_root": str(data_root),
        "repo_root": str(tmp_path),
        "plugins_dir": str(plugins_dir),
    }
    runtime = PluginRuntime(
        host_paths=host_paths,
        profile="bare",
        packages_dir=packages_dir,
        seed_packages=False,
    )
    _LIVE_RUNTIMES.append(runtime)
    runtime.start()
    bridge = runtime.plugin_packages_bridge()
    return runtime, bridge, data_root


def write_plugin(
    target: Path,
    plugin_id: str,
    *,
    version: str = "1.0.0",
    activation: str = "startup",
    python: bool = True,
    register_code: str | None = None,
    with_format: bool = False,
) -> Path:
    """在 target 目录写一份标准插件包（manifest + 可选 py + web）。"""
    target.mkdir(parents=True, exist_ok=True)
    (target / "web").mkdir(exist_ok=True)
    (target / "web" / "index.mjs").write_text("export default {}\n", encoding="utf-8")
    entries: dict[str, str] = {"web": "web/index.mjs"}
    if python:
        top = normalized_top_package(plugin_id)
        py_pkg = target / "py" / top
        py_pkg.mkdir(parents=True, exist_ok=True)
        (py_pkg / "__init__.py").write_text("", encoding="utf-8")
        body = register_code or "def register(ctx):\n    return None\n"
        (py_pkg / "plugin.py").write_text(body, encoding="utf-8")
        entries["python"] = f"py/{top}/plugin.py"
    manifest = {
        "schema": 1,
        "id": plugin_id,
        "name": f"测试插件 {plugin_id}",
        "version": version,
        "apiVersion": "1",
        "activation": activation,
        "entries": entries,
        "permissions": [],
        "contributes": {},
    }
    if with_format:
        manifest["format"] = "apphub-plugin"
    (target / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return target


def make_app_install(
    root: Path,
    *,
    plugins: list[tuple[str, Path]] | None = None,
    yaml_text: str | None = None,
    root_plugin: Path | None = None,
) -> Path:
    """构造应用安装目录：复制插件源码到指定相对路径并写 apphub.yaml。"""
    root.mkdir(parents=True, exist_ok=True)
    (root / "run.py").write_text("print('app')\n", encoding="utf-8")
    for rel, source in plugins or []:
        dest = root / rel
        if dest.exists():
            shutil.rmtree(dest)
        shutil.copytree(source, dest)
    if root_plugin is not None:
        for item in root_plugin.iterdir():
            dest = root / item.name
            if item.is_dir():
                if dest.exists():
                    shutil.rmtree(dest)
                shutil.copytree(item, dest)
            else:
                shutil.copy2(item, dest)
    if yaml_text is not None:
        (root / "apphub.yaml").write_text(yaml_text, encoding="utf-8")
    return root


def install_row(ident: str, root: Path, *, app_id: str = "a1", version: str = "1.0.0") -> dict:
    return {"id": ident, "app_id": app_id, "version": version, "install_path": str(root)}


COUNTER_CODE = textwrap.dedent(
    """
    from pathlib import Path

    def register(ctx):
        path = Path(ctx.host_paths["data_root"]) / "register-counter.txt"
        with path.open("a", encoding="utf-8") as fh:
            fh.write(ctx.plugin_id + "\\n")
        return None
    """
)


# ------------------------------------------------------------------ 场景 ①


def test_plain_directory_yields_none_and_no_plugin_side_effect(tmp_path):
    runtime, bridge, _data = make_runtime(tmp_path)
    app_root = make_app_install(tmp_path / "app-plain")
    # 普通软件 manifest.json（没有 format 标记）必须忽略
    (app_root / "manifest.json").write_text(
        json.dumps({"name": "普通软件", "version": "1.0"}), encoding="utf-8"
    )
    row = install_row("i_plain", app_root)
    assert bridge.inspect_install(row) == {"source": "none", "plugins": []}
    result = bridge.deploy_from_install(row)
    assert result["state"] == "none"
    assert result["plugins"] == []
    assert [p for p in runtime.plugins_dir.iterdir() if p.is_dir()] == []
    assert runtime.state_store.get()["plugins"] == {}


# ------------------------------------------------------------------ 场景 ② / ③


def test_yaml_plugins_deploy_copy_state_and_activate(tmp_path):
    runtime, bridge, _data = make_runtime(tmp_path)
    # 官方 id 免 consent，方便验证「部署即激活」
    front_src = write_plugin(tmp_path / "src-front", "apphub-notes", python=False)
    py_src = write_plugin(tmp_path / "src-py", "apphub-resource", python=True)
    app_root = make_app_install(
        tmp_path / "app-yaml",
        plugins=[("bundle/front", front_src), ("bundle/py", py_src)],
        yaml_text=(
            "schemaVersion: 1\n"
            "appId: a1\n"
            "version: '1.0.0'\n"
            "plugins:\n"
            "  - path: bundle/front\n"
            "  - path: bundle/py\n"
        ),
    )
    row = install_row("i1", app_root)
    result = bridge.deploy_from_install(row)
    assert result["state"] == "ok", result
    by_id = {item["id"]: item for item in result["plugins"]}
    assert by_id["apphub-notes"]["state"] == "active"
    assert by_id["apphub-resource"]["state"] == "active"
    # 复制为独立副本
    assert (runtime.plugins_dir / "apphub-notes@1.0.0" / "manifest.json").is_file()
    assert (runtime.plugins_dir / "apphub-resource@1.0.0" / "manifest.json").is_file()
    state = runtime.state_store.get()["plugins"]
    for pid in ("apphub-notes", "apphub-resource"):
        assert state[pid]["origin"] == "app"
        assert state[pid]["install_refs"] == ["i1"]
        assert state[pid]["enabled"] is True
        assert runtime.get_plugin(pid)["status"] == "active"


def test_root_manifest_with_format_marker_is_deployed(tmp_path):
    runtime, bridge, _data = make_runtime(tmp_path)
    root_plugin = write_plugin(
        tmp_path / "src-root", "apphub-notes", version="2.0.0", python=False, with_format=True
    )
    app_root = make_app_install(tmp_path / "app-root-plugin", root_plugin=root_plugin)
    row = install_row("i_root", app_root)
    info = bridge.inspect_install(row)
    assert info["source"] == "root_manifest"
    assert [item["id"] for item in info["plugins"]] == ["apphub-notes"]
    result = bridge.deploy_from_install(row)
    assert result["state"] == "ok", result
    assert result["plugins"][0]["state"] == "active"
    assert (runtime.plugins_dir / "apphub-notes@2.0.0").is_dir()


# ------------------------------------------------------------------ 场景 ④ / on-demand


def test_third_party_pending_consent_does_not_execute_then_activates(tmp_path):
    runtime, bridge, data_root = make_runtime(tmp_path)
    src = write_plugin(
        tmp_path / "src-third",
        "test-consent-plugin",
        python=True,
        register_code=COUNTER_CODE,
    )
    app_root = make_app_install(
        tmp_path / "app-third",
        plugins=[("bundle", src)],
        yaml_text="schemaVersion: 1\nappId: a1\nversion: '1.0.0'\nplugins:\n  - path: bundle\n",
    )
    row = install_row("i_third", app_root)
    result = bridge.deploy_from_install(row)
    assert result["state"] == "pending_consent", result
    plugin = result["plugins"][0]
    assert plugin["state"] == "pending_consent"
    consent = plugin["consent"]
    assert consent and len(consent["digest"]) == 64
    counter = data_root / "register-counter.txt"
    assert not counter.exists(), "未确认前绝不能执行第三方插件 Python"
    assert runtime.get_plugin("test-consent-plugin")["status"] == "pending_consent"

    runtime.set_consent("test-consent-plugin", consent["digest"], True)
    assert counter.read_text(encoding="utf-8").splitlines() == ["test-consent-plugin"]
    assert runtime.get_plugin("test-consent-plugin")["status"] == "active"


def test_on_demand_plugin_not_activated_until_requested(tmp_path):
    runtime, bridge, data_root = make_runtime(tmp_path)
    src = write_plugin(
        tmp_path / "src-ondemand",
        "test-on-demand",
        activation="on-demand",
        python=True,
        register_code=COUNTER_CODE,
    )
    app_root = make_app_install(
        tmp_path / "app-ondemand",
        plugins=[("bundle", src)],
        yaml_text="schemaVersion: 1\nappId: a1\nversion: '1.0.0'\nplugins:\n  - path: bundle\n",
    )
    result = bridge.deploy_from_install(install_row("i_od", app_root))
    assert result["plugins"][0]["state"] == "pending_consent"
    consent = result["plugins"][0]["consent"]
    runtime.set_consent("test-on-demand", consent["digest"], True)
    # 已确认但按需插件仍未激活
    assert runtime.get_plugin("test-on-demand")["status"] == "inactive"
    counter = data_root / "register-counter.txt"
    assert not counter.exists(), "on-demand 插件在首次请求前 register 必须为 0"


# ------------------------------------------------------------------ 场景 ⑤ / 选项


def test_repeat_deploy_idempotent_and_deploy_option_can_skip(tmp_path):
    runtime, bridge, _data = make_runtime(tmp_path)
    src = write_plugin(tmp_path / "src-idem", "apphub-notes", python=False)
    app_root = make_app_install(
        tmp_path / "app-idem",
        plugins=[("bundle", src)],
        yaml_text="schemaVersion: 1\nappId: a1\nversion: '1.0.0'\nplugins:\n  - path: bundle\n",
    )
    row = install_row("i_idem", app_root)
    first = bridge.deploy_from_install(row)
    second = bridge.deploy_from_install(row)
    assert first["state"] == "ok" and second["state"] == "ok"
    state = runtime.state_store.get()["plugins"]["apphub-notes"]
    assert state["install_refs"] == ["i_idem"], "重复部署不能重复追加 install_refs"
    dirs = [p.name for p in runtime.plugins_dir.iterdir() if p.is_dir()]
    assert dirs == ["apphub-notes@1.0.0"]

    skipped = bridge.deploy_from_install(row, {"deploy": False})
    assert skipped["state"] == "skipped"

    # 全局设置 auto_deploy_plugins=false（schema 默认值）也直接跳过
    runtime.settings_hub.register_schema(
        "apphub-apps",
        {"fields": {"auto_deploy_plugins": {"type": "boolean", "default": False}}},
    )
    skipped2 = bridge.deploy_from_install(install_row("i_other", app_root))
    assert skipped2["state"] == "skipped"


# ------------------------------------------------------------------ 场景 ⑥


def test_uninstall_trashes_app_plugin_keeps_data_and_respects_pinned_manual(tmp_path):
    runtime, bridge, data_root = make_runtime(tmp_path)
    # 1) 普通 app 插件：卸载 → 移 .trash，plugin-data 保留
    src_a = write_plugin(tmp_path / "src-a", "apphub-notes", python=False)
    app_a = make_app_install(
        tmp_path / "app-a",
        plugins=[("bundle", src_a)],
        yaml_text="schemaVersion: 1\nappId: a1\nversion: '1.0.0'\nplugins:\n  - path: bundle\n",
    )
    assert bridge.deploy_from_install(install_row("i_a", app_a))["state"] == "ok"
    plugin_data = data_root / "plugin-data" / "apphub-notes"
    plugin_data.mkdir(parents=True, exist_ok=True)
    (plugin_data / "user.txt").write_text("保留我", encoding="utf-8")
    summary = bridge.on_install_uninstalled("a1", "i_a")
    assert any(item["id"] == "apphub-notes" for item in summary["uninstalled"])
    assert not (runtime.plugins_dir / "apphub-notes@1.0.0").exists()
    assert list((data_root / ".trash").glob("apphub-notes@1.0.0-*"))
    assert (plugin_data / "user.txt").is_file(), "data/plugin-data 必须保留"
    assert "apphub-notes" not in runtime.state_store.get()["plugins"]

    # 2) pinned=true：只解引用，保留目录
    src_b = write_plugin(tmp_path / "src-b", "apphub-resource", python=False)
    app_b = make_app_install(
        tmp_path / "app-b",
        plugins=[("bundle", src_b)],
        yaml_text="schemaVersion: 1\nappId: a2\nversion: '1.0.0'\nplugins:\n  - path: bundle\n",
    )
    assert bridge.deploy_from_install(install_row("i_b", app_b, app_id="a2"))["state"] == "ok"
    runtime.set_state_plugin_fields("apphub-resource", pinned=True)
    summary_b = bridge.on_install_uninstalled("a2", "i_b")
    assert any(item["id"] == "apphub-resource" for item in summary_b["kept"])
    assert (runtime.plugins_dir / "apphub-resource@1.0.0").is_dir()
    state_b = runtime.state_store.get()["plugins"]["apphub-resource"]
    assert state_b["install_refs"] == [] and state_b["pinned"] is True

    # 3) origin=manual：只解引用，不卸载
    src_c = write_plugin(tmp_path / "src-c", "test-manual-plugin", python=False)
    app_c = make_app_install(
        tmp_path / "app-c",
        plugins=[("bundle", src_c)],
        yaml_text="schemaVersion: 1\nappId: a3\nversion: '1.0.0'\nplugins:\n  - path: bundle\n",
    )
    # 官方外插件会 pending_consent；这里只关心 origin=manual 的卸载保护
    bridge.deploy_from_install(install_row("i_c", app_c, app_id="a3"))
    runtime.set_state_plugin_fields("test-manual-plugin", origin="manual")
    summary_c = bridge.on_install_uninstalled("a3", "i_c")
    assert "test-manual-plugin" in summary_c["refs_updated"]
    assert not any(item["id"] == "test-manual-plugin" for item in summary_c["uninstalled"])
    assert (runtime.plugins_dir / "test-manual-plugin@1.0.0").is_dir()
    assert runtime.state_store.get()["plugins"]["test-manual-plugin"]["install_refs"] == []


# ------------------------------------------------------------------ 场景 ⑦


def test_bad_plugin_manifest_reports_code_without_touching_app(tmp_path):
    runtime, bridge, _data = make_runtime(tmp_path)
    bad_src = tmp_path / "src-bad"
    (bad_src / "web").mkdir(parents=True)
    (bad_src / "web" / "index.mjs").write_text("export default {}\n", encoding="utf-8")
    (bad_src / "manifest.json").write_text("{not-json", encoding="utf-8")
    app_root = make_app_install(
        tmp_path / "app-bad",
        plugins=[("bundle", bad_src)],
        yaml_text="schemaVersion: 1\nappId: a1\nversion: '1.0.0'\nplugins:\n  - path: bundle\n",
    )
    row = install_row("i_bad", app_root)
    result = bridge.deploy_from_install(row)
    assert result["state"] == "failed", result
    assert result["code"] == 6033
    assert Path(row["install_path"]).is_dir() and (app_root / "run.py").is_file()
    assert bridge.result_for_install("i_bad")["state"] == "failed"
    assert [p for p in runtime.plugins_dir.iterdir() if p.is_dir()] == []


def test_conflicting_same_version_directory_reports_per_plugin_error(tmp_path):
    runtime, bridge, _data = make_runtime(tmp_path)
    src1 = write_plugin(tmp_path / "src-conf-1", "apphub-notes", version="1.0.0", python=False)
    app1 = make_app_install(
        tmp_path / "app-conf-1",
        plugins=[("bundle", src1)],
        yaml_text="schemaVersion: 1\nappId: a1\nversion: '1.0.0'\nplugins:\n  - path: bundle\n",
    )
    assert bridge.deploy_from_install(install_row("i_conf1", app1))["state"] == "ok"
    # 同 id@ver 但内容不同 → 6033 冲突，不能悄悄覆盖已装插件
    src2 = write_plugin(tmp_path / "src-conf-2", "apphub-notes", version="1.0.0", python=False)
    (src2 / "extra.txt").write_text("different content", encoding="utf-8")
    app2 = make_app_install(
        tmp_path / "app-conf-2",
        plugins=[("bundle", src2)],
        yaml_text="schemaVersion: 1\nappId: a2\nversion: '1.0.0'\nplugins:\n  - path: bundle\n",
    )
    result = bridge.deploy_from_install(install_row("i_conf2", app2, app_id="a2"))
    assert result["state"] == "failed"
    plugin = result["plugins"][0]
    assert plugin["state"] == "error" and plugin["code"] == 6033


# ------------------------------------------------------------------ 场景 ⑧


def _version_capability_code(marker: str) -> str:
    return textwrap.dedent(
        f"""
        def register(ctx):
            ctx.register_capability(
                {{"object": "demo", "action": "version", "title": "版本", "description": "版本", "dangerous": False}},
                lambda args: {marker!r},
            )
            return None
        """
    )


def test_version_switch_reloads_new_module_and_keeps_refs(tmp_path):
    runtime, bridge, _data = make_runtime(tmp_path)
    pid = "apphub-notes"  # 官方 id 免 consent，专注验证热切版本
    v1_src = write_plugin(
        tmp_path / "src-v1",
        pid,
        version="1.0.0",
        register_code=_version_capability_code("v1"),
    )
    app1 = make_app_install(
        tmp_path / "app-v1",
        plugins=[("bundle", v1_src)],
        yaml_text="schemaVersion: 1\nappId: a1\nversion: '1.0.0'\nplugins:\n  - path: bundle\n",
    )
    row1 = install_row("i_v1", app1, app_id="a1", version="1.0.0")
    assert bridge.deploy_from_install(row1)["state"] == "ok"
    fqn = f"apphub:{pid}:demo.version"
    assert runtime.capabilities.invoke(fqn, {}, False) == "v1"

    v2_src = write_plugin(
        tmp_path / "src-v2",
        pid,
        version="1.1.0",
        register_code=_version_capability_code("v2"),
    )
    app2 = make_app_install(
        tmp_path / "app-v2",
        plugins=[("bundle", v2_src)],
        yaml_text="schemaVersion: 1\nappId: a1\nversion: '2.0.0'\nplugins:\n  - path: bundle\n",
    )
    row2 = install_row("i_v2", app2, app_id="a1", version="2.0.0")
    bridge.set_install_lookup(lambda ident: {"i_v2": row2, "i_v1": row1}.get(str(ident)))
    result = bridge.on_version_activated("a1", "i_v2")
    assert result["state"] == "ok", result
    plugin = result["plugins"][0]
    assert plugin["state"] == "active"
    assert runtime.get_plugin(pid)["version"] == "1.1.0"
    # sys.modules 必须已经切到新版目录，不能跑旧代码缓存
    assert runtime.capabilities.invoke(fqn, {}, False) == "v2"
    top = normalized_top_package(pid)
    loaded = [mod for name, mod in sys.modules.items() if name == top or name.startswith(top + ".")]
    assert loaded, "新版插件模块应已加载"
    assert all("1.1.0" in str(getattr(mod, "__file__", "")) for mod in loaded if getattr(mod, "__file__", ""))
    state = runtime.state_store.get()["plugins"][pid]
    assert "i_v2" in state["install_refs"] and "i_v1" in state["install_refs"]


def test_version_switch_third_party_requires_consent_and_keeps_old(tmp_path):
    runtime, bridge, _data = make_runtime(tmp_path)
    pid = "test-switch-plugin"
    v1_src = write_plugin(
        tmp_path / "src-v1", pid, version="1.0.0", register_code=_version_capability_code("old")
    )
    app1 = make_app_install(
        tmp_path / "app-v1",
        plugins=[("bundle", v1_src)],
        yaml_text="schemaVersion: 1\nappId: a1\nversion: '1.0.0'\nplugins:\n  - path: bundle\n",
    )
    row1 = install_row("i_old", app1)
    deployed = bridge.deploy_from_install(row1)
    consent = deployed["plugins"][0]["consent"]
    runtime.set_consent(pid, consent["digest"], True)
    assert runtime.get_plugin(pid)["status"] == "active"

    v2_src = write_plugin(
        tmp_path / "src-v2", pid, version="1.1.0", register_code=_version_capability_code("new")
    )
    app2 = make_app_install(
        tmp_path / "app-v2",
        plugins=[("bundle", v2_src)],
        yaml_text="schemaVersion: 1\nappId: a1\nversion: '2.0.0'\nplugins:\n  - path: bundle\n",
    )
    row2 = install_row("i_new", app2, version="2.0.0")
    bridge.set_install_lookup(lambda ident: {"i_old": row1, "i_new": row2}.get(str(ident)))
    result = bridge.on_version_activated("a1", "i_new")
    assert result["state"] == "pending_consent", result
    plugin = result["plugins"][0]
    assert plugin["state"] == "pending_consent"
    assert plugin["consent"]["digest"] == package_digest(v2_src)
    # 旧版本继续运行、新版本目录不落位
    assert runtime.get_plugin(pid)["status"] == "active"
    assert runtime.get_plugin(pid)["version"] == "1.0.0"
    assert not (runtime.plugins_dir / f"{pid}@1.1.0").exists()


# ------------------------------------------------------------------ 场景 ⑨


def test_bridge_persists_status_file_and_result_lookup(tmp_path):
    runtime, bridge, data_root = make_runtime(tmp_path)
    src = write_plugin(tmp_path / "src-status", "apphub-notes", python=False)
    app_root = make_app_install(
        tmp_path / "app-status",
        plugins=[("bundle", src)],
        yaml_text="schemaVersion: 1\nappId: a1\nversion: '1.0.0'\nplugins:\n  - path: bundle\n",
    )
    row = install_row("i_status", app_root)
    result = bridge.deploy_from_install(row)
    status_file = data_root / "plugin-deploy-status.json"
    assert status_file.is_file()
    raw = json.loads(status_file.read_text(encoding="utf-8"))
    assert raw["i_status"]["state"] == result["state"] == "ok"
    assert bridge.result_for_install("i_status") == result
    # 新桥实例能从盘上恢复结果
    reopened = PluginPackageBridgeImpl(runtime)
    assert reopened.result_for_install("i_status")["state"] == "ok"


def test_retry_deploy_uses_install_lookup(tmp_path):
    runtime, bridge, _data = make_runtime(tmp_path)
    src = write_plugin(tmp_path / "src-retry", "apphub-notes", python=False)
    app_root = make_app_install(
        tmp_path / "app-retry",
        plugins=[("bundle", src)],
        yaml_text="schemaVersion: 1\nappId: a1\nversion: '1.0.0'\nplugins:\n  - path: bundle\n",
    )
    row = install_row("i_retry", app_root)
    bridge.set_install_lookup(lambda ident: row if str(ident) == "i_retry" else None)
    result = bridge.retry_deploy("i_retry")
    assert result["state"] == "ok"
    assert runtime.get_plugin("apphub-notes")["status"] == "active"
    missing = bridge.retry_deploy("not-exists")
    assert missing["state"] == "failed" and missing["retryable"] is False
