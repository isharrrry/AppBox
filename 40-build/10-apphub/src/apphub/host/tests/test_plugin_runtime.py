"""PluginRuntime（P1 Task 1.5）核心行为断言。

所有测试把 host_paths 指到 tmp_path，用最小可用的临时插件（web/index.mjs +
py/apphub_<id>_lib/plugin.py 的 register(ctx)）验证状态机，不触碰真实数据目录。
"""

from __future__ import annotations

import json
import textwrap
import threading
import time
from pathlib import Path

import pytest

from apphub.adapters.outbound.pluginhost.package_installer import package_digest
from apphub.application.shared.errors import AppError
from apphub.host.plugin_runtime import PluginRuntime


# ------------------------------------------------------------------ 临时插件构造器


def write_plugin(
    plugins_dir: Path,
    plugin_id: str,
    *,
    version: str = "1.0.0",
    api_version: str = "1",
    activation: str = "startup",
    requires_plugins: dict | None = None,
    permissions: list[str] | None = None,
    contributes: dict | None = None,
    register_code: str | None = None,
    module_header: str = "",
    top_package: str | None = None,
) -> Path:
    """在 plugins_dir 下创建 `<id>@<ver>/` 临时插件包。"""
    dir_name = f"{plugin_id}@{version}"
    pkg_dir = plugins_dir / dir_name
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "web").mkdir(exist_ok=True)
    (pkg_dir / "web" / "index.mjs").write_text("export default {}\n", encoding="utf-8")

    # 与 ModuleLoader.normalized_top_package 同口径：官方 id 自带 apphub- 前缀时不再重复拼
    if top_package:
        package_name = top_package
    else:
        cleaned = plugin_id.replace("-", "_")
        if cleaned.startswith("apphub_"):
            cleaned = cleaned[len("apphub_") :]
        # 注意：测试夹具的顶层包名不要与真实官方包（apphub_services_lib 等）重名，
        # 否则夹具加载后 `sys.modules['apphub_services_lib']` 会长期指向临时目录，
        # 影响同进程里后续插件源码测试对真实子模块（如 outbound）的导入。
        package_name = "apphub_" + cleaned + "_fixture"
    py_pkg = pkg_dir / "py" / package_name
    py_pkg.mkdir(parents=True, exist_ok=True)
    (py_pkg / "__init__.py").write_text("", encoding="utf-8")
    body = register_code or "def register(ctx):\n    return None\n"
    (py_pkg / "plugin.py").write_text(module_header + "\n" + body, encoding="utf-8")

    manifest = {
        "schema": 1,
        "id": plugin_id,
        "name": f"测试插件 {plugin_id}",
        "version": version,
        "apiVersion": api_version,
        "activation": activation,
        "entries": {
            "web": "web/index.mjs",
            "python": f"py/{package_name}/plugin.py",
        },
        "permissions": list(permissions or []),
        "requires": {"plugins": dict(requires_plugins or {})} if requires_plugins else {},
        "contributes": dict(contributes or {}),
    }
    (pkg_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return pkg_dir


def state_entry(enabled: bool = True, origin: str = "seed", consent: str | None = None, pinned: bool = False) -> dict:
    return {
        "enabled": bool(enabled),
        "consent_digest": consent,
        "pinned": bool(pinned),
        "origin": origin,
        "install_refs": [],
    }


def make_runtime(
    tmp_path: Path,
    *,
    profile: str | None = "bare",
    state_plugins: dict | None = None,
    state_profile: str = "",
    safe_mode: bool = False,
    seed_packages: bool | None = None,
) -> tuple[PluginRuntime, Path, Path]:
    """构造指向 tmp_path 的 PluginRuntime；返回 (runtime, plugins_dir, packages_dir)。"""
    config_dir = tmp_path / "config"
    data_root = tmp_path / "data"
    plugins_dir = data_root / "plugins"
    packages_dir = tmp_path / "packages"
    for directory in (config_dir, data_root, plugins_dir, packages_dir):
        directory.mkdir(parents=True, exist_ok=True)
    if state_plugins is not None or state_profile:
        payload = {
            "profile": state_profile,
            "plugins": dict(state_plugins or {}),
            "preferred_providers": {},
            "route_overrides": {},
        }
        (data_root / "plugins-state.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    host_paths = {
        "config_dir": str(config_dir),
        "data_root": str(data_root),
        "repo_root": str(tmp_path),
        "plugins_dir": str(plugins_dir),
    }
    runtime = PluginRuntime(
        host_paths=host_paths,
        profile=profile,
        safe_mode=safe_mode,
        packages_dir=packages_dir,
        seed_packages=seed_packages,
    )
    return runtime, plugins_dir, packages_dir


def order_register_code() -> str:
    """register 时把自身 plugin_id 追加到 data_root/order.txt。"""
    return textwrap.dedent(
        """
        from pathlib import Path

        def register(ctx):
            path = Path(ctx.host_paths["data_root"]) / "order.txt"
            with path.open("a", encoding="utf-8") as fh:
                fh.write(ctx.plugin_id + "\\n")
            return None
        """
    )


def counter_register_code(extra_lines: str = "") -> str:
    """register 时把自身 plugin_id 追加到 data_root/register-count.txt。"""
    body = textwrap.dedent(
        """
        from pathlib import Path

        def register(ctx):
            path = Path(ctx.host_paths["data_root"]) / "register-count.txt"
            with path.open("a", encoding="utf-8") as fh:
                fh.write(ctx.plugin_id + "\\n")
        """
    )
    # extra_lines 需自带正确缩进（4 空格）
    return body + (extra_lines + "\n" if extra_lines else "") + "    return None\n"


def read_lines(path: Path) -> list[str]:
    if not path.is_file():
        return []
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# ------------------------------------------------------------------ 拓扑 / 依赖 / 兼容性


def test_topological_order_activates_dependency_first(tmp_path):
    # 目录名字典序：test-aaa 在前；依赖方向要求 test-zzz 先激活，验证不是靠目录顺序碰巧成功
    runtime, plugins_dir, _packages = make_runtime(
        tmp_path,
        state_plugins={},
    )
    write_plugin(
        plugins_dir,
        "test-aaa",
        requires_plugins={"test-zzz": "^1.0.0"},
        register_code=order_register_code(),
    )
    write_plugin(plugins_dir, "test-zzz", register_code=order_register_code())
    runtime.state_store.update(
        lambda state: state["plugins"].update(
            {"test-aaa": state_entry(), "test-zzz": state_entry()}
        )
    )

    result = runtime.start()

    assert result["statuses"]["test-aaa"] == "active"
    assert result["statuses"]["test-zzz"] == "active"
    order = read_lines(tmp_path / "data" / "order.txt")
    assert order == ["test-zzz", "test-aaa"]
    assert result["order"].index("test-zzz") < result["order"].index("test-aaa")


def test_dependency_cycle_marks_error_6030(tmp_path):
    runtime, plugins_dir, _packages = make_runtime(tmp_path)
    write_plugin(plugins_dir, "test-cyc-a", requires_plugins={"test-cyc-b": "^1.0.0"})
    write_plugin(plugins_dir, "test-cyc-b", requires_plugins={"test-cyc-a": "^1.0.0"})
    runtime.state_store.update(
        lambda state: state["plugins"].update(
            {"test-cyc-a": state_entry(), "test-cyc-b": state_entry()}
        )
    )

    runtime.start()

    for pid in ("test-cyc-a", "test-cyc-b"):
        view = runtime.get_plugin(pid)
        assert view["status"] == "error"
        assert view["error"]["code"] == 6030
        assert any(diag["code"] == 6030 for diag in view["diagnostics"])


def test_api_version_mismatch_is_incompatible(tmp_path):
    runtime, plugins_dir, _packages = make_runtime(tmp_path)
    pkg = write_plugin(
        plugins_dir,
        "test-incompat",
        api_version="2.0.0",
        register_code=counter_register_code(),
    )
    runtime.state_store.update(lambda state: state["plugins"].update({"test-incompat": state_entry()}))

    runtime.start()

    assert runtime.plugin_state("test-incompat") == "incompatible"
    assert runtime.get_plugin("test-incompat")["error"] is None
    assert not (tmp_path / "data" / "register-count.txt").exists()
    assert pkg.is_dir()


def test_missing_dependency_is_blocked(tmp_path):
    runtime, plugins_dir, _packages = make_runtime(tmp_path)
    write_plugin(
        plugins_dir,
        "test-needy",
        requires_plugins={"test-absent": "^1.0.0"},
        register_code=counter_register_code(),
    )
    runtime.state_store.update(lambda state: state["plugins"].update({"test-needy": state_entry()}))

    runtime.start()

    assert runtime.plugin_state("test-needy") == "blocked_missing_dep"
    assert not (tmp_path / "data" / "register-count.txt").exists()


# ------------------------------------------------------------------ on-demand / 超时锁定


def test_on_demand_not_registered_until_ensure_active_and_concurrent_once(tmp_path):
    runtime, plugins_dir, _packages = make_runtime(tmp_path)
    write_plugin(
        plugins_dir,
        "test-demand",
        activation="on-demand",
        register_code=textwrap.dedent(
            """
            import time
            from pathlib import Path

            def register(ctx):
                time.sleep(0.15)
                path = Path(ctx.host_paths["data_root"]) / "register-count.txt"
                with path.open("a", encoding="utf-8") as fh:
                    fh.write(ctx.plugin_id + "\\n")
                return None
            """
        ),
    )
    runtime.state_store.update(lambda state: state["plugins"].update({"test-demand": state_entry()}))

    runtime.start()

    assert runtime.plugin_state("test-demand") == "inactive"
    assert read_lines(tmp_path / "data" / "register-count.txt") == []

    barrier = threading.Barrier(10)
    errors: list[BaseException] = []

    def worker():
        try:
            barrier.wait(timeout=5)
            runtime.ensure_active("test-demand")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert errors == []
    assert runtime.plugin_state("test-demand") == "active"
    assert read_lines(tmp_path / "data" / "register-count.txt") == ["test-demand"]


def test_register_timeout_locks_and_ctx_blocks_late_write(tmp_path):
    runtime, plugins_dir, _packages = make_runtime(tmp_path)
    write_plugin(
        plugins_dir,
        "test-slow",
        register_code=textwrap.dedent(
            """
            import time
            from pathlib import Path

            def register(ctx):
                data = Path(ctx.host_paths["data_root"])
                with (data / "register-count.txt").open("a", encoding="utf-8") as fh:
                    fh.write(ctx.plugin_id + "\\n")
                time.sleep(6)
                try:
                    ctx.register_capability({"object": "late", "action": "write"}, lambda args: True)
                    with (data / "late-write.txt").open("a", encoding="utf-8") as fh:
                        fh.write("succeeded\\n")
                except Exception:
                    pass
                return None
            """
        ),
    )
    runtime.state_store.update(lambda state: state["plugins"].update({"test-slow": state_entry()}))

    runtime.start()

    view = runtime.get_plugin("test-slow")
    assert view["status"] == "error"
    assert view["error"]["code"] == 6032
    assert view["error"]["locked"] is True

    # 等迟到写真正发生（6s 后）：ctx 已失效，注册表不能留下任何痕迹
    time.sleep(1.5)
    assert runtime.capabilities.list_entries(owner="test-slow") == []
    assert runtime.registry.routes.all_prefixes() == {}
    assert read_lines(tmp_path / "data" / "late-write.txt") == []
    assert read_lines(tmp_path / "data" / "register-count.txt") == ["test-slow"]

    # 后续 3 次 ensure-active / activate 一律 6029，且不再起第二次 register
    for _ in range(3):
        with pytest.raises(AppError) as exc_info:
            runtime.ensure_active("test-slow")
        assert exc_info.value.code == 6029
        with pytest.raises(AppError) as exc_info2:
            runtime.activate("test-slow")
        assert exc_info2.value.code == 6029
    assert read_lines(tmp_path / "data" / "register-count.txt") == ["test-slow"]

    # 显式 disable 可以复位锁
    runtime.disable("test-slow")
    assert runtime.plugin_state("test-slow") == "disabled"
    assert runtime.get_plugin("test-slow")["error"] is None


# ------------------------------------------------------------------ consent / 安全模式


def test_non_official_requires_consent_then_activates(tmp_path):
    runtime, plugins_dir, _packages = make_runtime(tmp_path)
    pkg_dir = write_plugin(
        plugins_dir,
        "test-consent",
        permissions=["process.manage", "net.outbound"],
        register_code=counter_register_code(),
    )
    runtime.state_store.update(
        lambda state: state["plugins"].update({"test-consent": state_entry(origin="manual")})
    )

    runtime.start()

    view = runtime.get_plugin("test-consent")
    assert view["status"] == "pending_consent"
    assert read_lines(tmp_path / "data" / "register-count.txt") == []
    consent = view["consent"]
    assert consent is not None
    digest = package_digest(pkg_dir)
    assert consent["digest"] == digest
    assert consent["digestShort"] == digest[:12]
    assert consent["id"] == "test-consent"
    assert consent["version"] == "1.0.0"
    assert consent["has_python"] is True
    assert consent["unverified"] is True
    assert consent["file_count"] >= 4
    labels = {item["id"]: item["label"] for item in consent["permissions"]}
    assert set(labels) == {"process.manage", "net.outbound"}
    assert "进程" in labels["process.manage"]

    with pytest.raises(AppError) as wrong_digest:
        runtime.set_consent("test-consent", "0" * 64, True)
    assert wrong_digest.value.code == 6031

    with pytest.raises(AppError) as no_confirm:
        runtime.set_consent("test-consent", digest, False)
    assert no_confirm.value.code == 6010

    runtime.set_consent("test-consent", digest, True)
    assert runtime.plugin_state("test-consent") == "active"
    assert read_lines(tmp_path / "data" / "register-count.txt") == ["test-consent"]
    # consent_digest 已落盘
    saved = json.loads((tmp_path / "data" / "plugins-state.json").read_text(encoding="utf-8"))
    assert saved["plugins"]["test-consent"]["consent_digest"] == digest


def test_safe_mode_skips_all_plugins_without_import(tmp_path):
    marker_name = "imported.txt"
    header = textwrap.dedent(
        f"""
        from pathlib import Path
        _p = Path(__file__).resolve().parents[4] / "{marker_name}"
        with _p.open("a", encoding="utf-8") as _fh:
            _fh.write("imported\\n")
        """
    )
    runtime, plugins_dir, packages_dir = make_runtime(tmp_path, profile="standard", safe_mode=True)
    # 官方包放 packages/，standard 会 seed 进来
    write_plugin(packages_dir, "apphub-services", module_header=header)
    # 另一个非官方 seed 插件（免 consent），安全模式也应跳过
    write_plugin(plugins_dir, "test-safe", module_header=header)
    runtime.state_store.update(
        lambda state: state["plugins"].update({"test-safe": state_entry(origin="seed")})
    )

    result = runtime.start()

    assert result["safe_mode"] is True
    assert runtime.plugin_state("apphub-services") == "safe_mode_skipped"
    assert runtime.plugin_state("test-safe") == "safe_mode_skipped"
    assert not (tmp_path / "data" / marker_name).exists()
    payload = runtime.list_plugins_payload()
    assert payload["safe_mode"] is True
    assert all(view["status"] == "safe_mode_skipped" for view in payload["plugins"])
    assert all(view["contributes"]["nav"] == [] for view in payload["plugins"])


# ------------------------------------------------------------------ 租约与依赖拦截


def test_disable_blocked_by_lease_and_dependents_6034(tmp_path):
    runtime, plugins_dir, _packages = make_runtime(tmp_path)
    write_plugin(
        plugins_dir,
        "test-lease",
        register_code=textwrap.dedent(
            """
            def register(ctx):
                lease = ctx.acquire_lease("部署写事务")

                def release(args):
                    ctx.release_lease(lease)
                    return {"released": True}

                ctx.register_capability({"object": "lease", "action": "release"}, release)
                return None
            """
        ),
    )
    write_plugin(plugins_dir, "test-base")
    write_plugin(plugins_dir, "test-dep", requires_plugins={"test-base": "^1.0.0"})
    runtime.state_store.update(
        lambda state: state["plugins"].update(
            {
                "test-lease": state_entry(),
                "test-base": state_entry(),
                "test-dep": state_entry(),
            }
        )
    )

    runtime.start()
    assert runtime.plugin_state("test-lease") == "active"
    assert runtime.is_active("test-dep")

    # 活跃租约未释放：6034
    with pytest.raises(AppError) as lease_err:
        runtime.disable("test-lease")
    assert lease_err.value.code == 6034

    runtime.capabilities.invoke("apphub:test-lease:lease.release", {}, False)
    runtime.disable("test-lease")
    assert runtime.plugin_state("test-lease") == "disabled"

    # 依赖方仍启用：6034
    with pytest.raises(AppError) as dep_err:
        runtime.disable("test-base")
    assert dep_err.value.code == 6034
    runtime.disable("test-dep")
    runtime.disable("test-base")
    assert runtime.plugin_state("test-base") == "disabled"


# ------------------------------------------------------------------ seed / profile / ops 保底


def test_profile_seed_idempotent_and_ops_guard(tmp_path):
    # 1) standard：seed 全部官方包并启用
    runtime, plugins_dir, packages_dir = make_runtime(tmp_path / "std", profile="standard")
    write_plugin(packages_dir, "apphub-services", version="1.0.0")
    write_plugin(packages_dir, "apphub-notes", version="1.0.0")

    first = runtime.start()
    assert first["profile"] == "standard"
    assert sorted(first["seeded"]["copied"]) == ["apphub-notes@1.0.0", "apphub-services@1.0.0"]
    assert runtime.plugin_state("apphub-services") == "active"
    assert runtime.plugin_state("apphub-notes") == "active"
    assert sorted(p.name for p in plugins_dir.iterdir()) == [
        "apphub-notes@1.0.0",
        "apphub-services@1.0.0",
    ]

    # 2) 第二次启动幂等：不再复制、不重复目录、仍 active
    runtime2, _, _ = make_runtime(tmp_path / "std", profile="standard")
    second = runtime2.start()
    assert second["seeded"]["copied"] == []
    assert sorted(p.name for p in plugins_dir.iterdir()) == [
        "apphub-notes@1.0.0",
        "apphub-services@1.0.0",
    ]
    assert runtime2.plugin_state("apphub-services") == "active"
    assert runtime2.plugin_state("apphub-notes") == "active"

    # 3) 全新 state + bare：不 seed，profile 记录为 bare
    bare_rt, bare_plugins, _ = make_runtime(tmp_path / "bare", profile=None)
    bare_result = bare_rt.start()
    assert bare_result["profile"] == "bare"
    assert bare_result["seeded"]["copied"] == []
    assert list(bare_plugins.iterdir()) == []
    # APPHUB_PROFILE 优先于 state.profile
    import os

    env_rt, env_plugins, env_packages = make_runtime(
        tmp_path / "env", profile=None, state_profile="bare"
    )
    write_plugin(env_packages, "apphub-services", version="1.0.0")
    os.environ["APPHUB_PROFILE"] = "standard"
    try:
        env_rt2 = PluginRuntime(
            host_paths={
                "config_dir": str(tmp_path / "env" / "config"),
                "data_root": str(tmp_path / "env" / "data"),
                "repo_root": str(tmp_path / "env"),
                "plugins_dir": str(env_plugins),
            },
            profile=None,
            packages_dir=env_packages,
        )
        env_result = env_rt2.start()
    finally:
        os.environ.pop("APPHUB_PROFILE", None)
    assert env_result["profile"] == "standard"
    assert env_rt2.plugin_state("apphub-services") == "active"

    # 4) ops 保底：apphub-services 缺失/未启用时自动 seed 并启用
    ops_rt, ops_plugins, ops_packages = make_runtime(
        tmp_path / "ops",
        profile="ops",
        state_plugins={"apphub-services": state_entry(enabled=False)},
    )
    write_plugin(ops_packages, "apphub-services", version="1.0.0")
    ops_result = ops_rt.start()
    assert ops_result["profile"] == "ops"
    assert "apphub-services@1.0.0" in ops_result["seeded"]["copied"]
    assert ops_rt.get_plugin("apphub-services")["enabled"] is True
    assert ops_rt.plugin_state("apphub-services") == "active"

    # 目录已在但被禁用：ops 依然兜底启用
    ops_rt.disable("apphub-services")
    assert ops_rt.get_plugin("apphub-services")["enabled"] is False
    ops_rt2, _, _ = make_runtime(tmp_path / "ops", profile="ops")
    ops_rt2.start()
    assert ops_rt2.get_plugin("apphub-services")["enabled"] is True
    assert ops_rt2.plugin_state("apphub-services") == "active"


# ------------------------------------------------------------------ reload（新版本 / 回滚）


def test_reload_switches_version_and_rolls_back_on_failure(tmp_path):
    runtime, plugins_dir, _packages = make_runtime(tmp_path)
    write_plugin(
        plugins_dir,
        "test-alpha",
        version="1.0.0",
        register_code=textwrap.dedent(
            """
            def register(ctx):
                ctx.register_capability({"object": "demo", "action": "get"}, lambda args: {"version": "v1"})
                return None
            """
        ),
    )
    runtime.state_store.update(lambda state: state["plugins"].update({"test-alpha": state_entry()}))
    runtime.start()
    assert runtime.get_plugin("test-alpha")["version"] == "1.0.0"
    assert runtime.capabilities.invoke("apphub:test-alpha:demo.get", {}, False) == {"version": "v1"}

    # 放入 2.0.0 后 reload：必须清 sys.modules，返回新版本标记
    write_plugin(
        plugins_dir,
        "test-alpha",
        version="2.0.0",
        register_code=textwrap.dedent(
            """
            def register(ctx):
                ctx.register_capability({"object": "demo", "action": "get"}, lambda args: {"version": "v2"})
                return None
            """
        ),
    )
    view = runtime.reload("test-alpha")
    assert view["version"] == "2.0.0"
    assert view["status"] == "active"
    assert runtime.get_plugin("test-alpha")["version"] == "2.0.0"
    assert runtime.capabilities.invoke("apphub:test-alpha:demo.get", {}, False) == {"version": "v2"}

    # 3.0.0 register 抛错：reload 报错并回滚到仍保留在磁盘的 2.0.0
    write_plugin(
        plugins_dir,
        "test-alpha",
        version="3.0.0",
        register_code="def register(ctx):\n    raise RuntimeError('boom')\n",
    )
    with pytest.raises(AppError) as exc_info:
        runtime.reload("test-alpha")
    assert exc_info.value.code == 6032
    assert "回滚" in exc_info.value.message
    assert runtime.plugin_state("test-alpha") == "active"
    assert runtime.get_plugin("test-alpha")["version"] == "2.0.0"
    assert runtime.capabilities.invoke("apphub:test-alpha:demo.get", {}, False) == {"version": "v2"}


# ------------------------------------------------------------------ 列表契约（visible / routes / payload）


def test_list_payload_visible_strict_true_and_route_effective(tmp_path):
    runtime, plugins_dir, _packages = make_runtime(tmp_path)
    contributes_a = {
        "nav": [
            {
                "path": "/ui-a",
                "label": "A",
                "visibleWhen": {"capability": "apphub:test-ui-a:vis.check"},
            }
        ],
        "routes": [{"path": "/same", "title": "A 页"}],
        "capabilities": [
            {"object": "vis", "action": "check", "title": "可见性", "dangerous": False}
        ],
    }
    contributes_b = {
        "nav": [
            {
                "path": "/ui-b",
                "label": "B",
                "visibleWhen": {"capability": "apphub:test-ui-b:vis.check"},
            }
        ],
        "routes": [{"path": "/same", "title": "B 页"}],
        "capabilities": [
            {"object": "vis", "action": "check", "title": "可见性", "dangerous": False}
        ],
    }
    write_plugin(
        plugins_dir,
        "test-ui-a",
        contributes=contributes_a,
        register_code=textwrap.dedent(
            """
            def register(ctx):
                ctx.register_capability({"object": "vis", "action": "check"}, lambda args: True)
                ctx.register_service("demo.svc", {"who": "test-ui-a"})
                return None
            """
        ),
    )
    write_plugin(
        plugins_dir,
        "test-ui-b",
        contributes=contributes_b,
        register_code=textwrap.dedent(
            """
            def register(ctx):
                # 返回 1 不是 True：严格 `is True` 才算可见
                ctx.register_capability({"object": "vis", "action": "check"}, lambda args: 1)
                ctx.register_service("demo.svc", {"who": "test-ui-b"})
                return None
            """
        ),
    )
    runtime.state_store.update(
        lambda state: state["plugins"].update(
            {"test-ui-a": state_entry(), "test-ui-b": state_entry()}
        )
    )
    runtime.start()

    payload = runtime.list_plugins_payload()
    assert set(payload) >= {
        "revision",
        "plugins",
        "diagnostics",
        "route_overrides",
        "preferred_providers",
        "root_claimed",
        "profile",
        "safe_mode",
    }
    plugins = {item["id"]: item for item in payload["plugins"]}
    a, b = plugins["test-ui-a"], plugins["test-ui-b"]

    # 可见性严格 is True：A 返回 True 可见；B 返回 1 不可见
    assert a["contributes"]["nav"][0]["visible"] is True
    assert b["contributes"]["nav"][0]["visible"] is False

    # 路由默认按 id 字典序先到先得：A 胜出，B 未生效且带 6030 诊断
    assert a["contributes"]["routes"][0]["effective"] is True
    assert b["contributes"]["routes"][0]["effective"] is False
    assert any(diag["code"] == 6030 for diag in b["diagnostics"])

    # entryUrl / webBaseUrl 按 /plugin-assets/<id>@<ver>/ 拼接
    assert a["webBaseUrl"] == "/plugin-assets/test-ui-a@1.0.0/"
    assert a["entryUrl"] == "/plugin-assets/test-ui-a@1.0.0/index.mjs"

    # route_overrides 指定 B 后 B 变为 effective，A 不再生效
    runtime.set_route_overrides({"/same": "test-ui-b"})
    payload2 = runtime.list_plugins_payload()
    plugins2 = {item["id"]: item for item in payload2["plugins"]}
    assert plugins2["test-ui-b"]["contributes"]["routes"][0]["effective"] is True
    assert plugins2["test-ui-a"]["contributes"]["routes"][0]["effective"] is False
    assert payload2["route_overrides"] == {"/same": "test-ui-b"}

    # preferred_providers：默认同优先级按 id 字典序（A）；显式指向 B 后切换
    assert runtime.services.get("demo.svc") == {"who": "test-ui-a"}
    runtime.set_preferred_providers({"demo.svc": "test-ui-b"})
    assert runtime.services.get("demo.svc") == {"who": "test-ui-b"}
    assert runtime.list_plugins_payload()["preferred_providers"] == {"demo.svc": "test-ui-b"}


def test_install_package_returns_pending_consent_view(tmp_path):
    runtime, plugins_dir, _packages = make_runtime(tmp_path)
    source_root = tmp_path / "src-pkgs"
    pkg = write_plugin(source_root, "test-installed", version="1.0.0")

    view = runtime.install_package(dir_path=pkg, origin="manual", enable=True, auto_enable=True)

    assert view["id"] == "test-installed"
    assert view["version"] == "1.0.0"
    assert view["status"] == "pending_consent"
    assert view["consent"]["digest"] == package_digest(pkg)
    assert runtime.has_package("test-installed")
    assert (plugins_dir / "test-installed@1.0.0" / "manifest.json").is_file()
    # 安装事务完成后 ops 日志不残留
    ops = json.loads((tmp_path / "data" / "plugin-ops.json").read_text(encoding="utf-8"))
    assert ops["operations"] == []


def test_run_startup_phases_in_order_and_hot_install_replays(tmp_path):
    phase_code = textwrap.dedent(
        """
        from pathlib import Path

        def _mark(ctx, phase):
            path = Path(ctx.host_paths["data_root"]) / "phases.txt"
            with path.open("a", encoding="utf-8") as fh:
                fh.write(ctx.plugin_id + ":" + phase + "\\n")

        def register(ctx):
            ctx.on_phase("recover", lambda: _mark(ctx, "recover"))
            ctx.on_phase("reconcile", lambda: _mark(ctx, "reconcile"))
            ctx.on_phase("daemon", lambda: _mark(ctx, "daemon"))
            return None
        """
    )
    runtime, plugins_dir, _packages = make_runtime(tmp_path)
    write_plugin(plugins_dir, "test-phase", register_code=phase_code)
    runtime.state_store.update(lambda state: state["plugins"].update({"test-phase": state_entry()}))
    runtime.start()

    phases = runtime.run_startup_phases()
    assert phases == {"recover": 1, "reconcile": 1, "daemon": 1}
    assert read_lines(tmp_path / "data" / "phases.txt") == [
        "test-phase:recover",
        "test-phase:reconcile",
        "test-phase:daemon",
    ]
    # 各阶段只执行一次
    assert runtime.run_startup_phases() == {"recover": 0, "reconcile": 0, "daemon": 0}

    # 阶段已跑过后热装插件：应立刻补跑它自己的三阶段回调
    source = write_plugin(tmp_path / "source-pkgs", "test-hot", register_code=phase_code)
    view = runtime.install_package(dir_path=source, origin="seed", enable=True, auto_enable=True)
    assert view["status"] == "active"
    assert read_lines(tmp_path / "data" / "phases.txt")[3:] == [
        "test-hot:recover",
        "test-hot:reconcile",
        "test-hot:daemon",
    ]


def test_uninstall_moves_dir_to_trash_and_pinned_keeps(tmp_path):
    runtime, plugins_dir, _packages = make_runtime(tmp_path)
    write_plugin(plugins_dir, "test-rm", version="1.0.0")
    write_plugin(plugins_dir, "test-pin", version="1.0.0")
    runtime.state_store.update(
        lambda state: state["plugins"].update(
            {"test-rm": state_entry(), "test-pin": state_entry()}
        )
    )
    runtime.start()

    result = runtime.uninstall("test-rm")
    assert result["uninstalled"] is True
    assert not (plugins_dir / "test-rm@1.0.0").exists()
    assert Path(result["trash_path"]).is_dir()
    assert runtime.plugin_state("test-rm") == ""
    assert "test-rm" not in runtime.state_store.get()["plugins"]

    # pinned：保留目录与期望态记录（disabled），不移 .trash
    runtime.set_state_plugin_fields("test-pin", pinned=True)
    kept = runtime.uninstall("test-pin")
    assert kept["uninstalled"] is False
    assert kept["kept"] is True
    assert (plugins_dir / "test-pin@1.0.0").is_dir()
    entry = runtime.state_store.plugin("test-pin")
    assert entry["pinned"] is True and entry["enabled"] is False
    assert runtime.plugin_state("test-pin") == "disabled"


# ---------------------------------------------------------------- on-demand：能力调用与官方槽惰性激活


def _enable_seed(runtime, plugin_id: str) -> None:
    """把夹具插件写成已启用 + seed 来源（免 consent）并重新扫描。"""

    def mut(state: dict) -> None:
        state["plugins"][plugin_id] = {
            "enabled": True,
            "consent_digest": None,
            "pinned": False,
            "origin": "seed",
            "install_refs": [],
        }

    runtime.state_store.update(mut)
    runtime.scan_and_plan()


def test_on_demand_capability_invocation_lazily_activates_but_visible_when_does_not(tmp_path):
    runtime, plugins_dir, _packages = make_runtime(tmp_path)
    write_plugin(
        plugins_dir,
        "test-cap-demand",
        activation="on-demand",
        contributes={
            "nav": [
                {
                    "path": "/demand",
                    "label": "按需能力",
                    "visibleWhen": {"capability": "apphub:test-cap-demand:demo.ready"},
                }
            ],
            "capabilities": [
                {"object": "demo", "action": "ping", "title": "Ping"},
                {"object": "demo", "action": "ready", "title": "Ready"},
            ],
        },
        register_code=counter_register_code(
            '    ctx.register_capability('
            '{"object": "demo", "action": "ping", "title": "Ping"}, '
            "lambda args: {'pong': True})\n"
            '    ctx.register_capability('
            '{"object": "demo", "action": "ready", "title": "Ready"}, '
            "lambda args: True)"
        ),
    )
    _enable_seed(runtime, "test-cap-demand")
    counter = tmp_path / "data" / "register-count.txt"

    assert runtime.plugin_state("test-cap-demand") == "inactive"
    # visibleWhen 求值直接读能力注册表，不触发 on-demand 插件激活
    first_payload = runtime.list_plugins_payload()
    assert runtime.plugin_state("test-cap-demand") == "inactive"
    assert not counter.exists()
    first_nav = next(
        nav
        for plugin in first_payload["plugins"]
        if plugin["id"] == "test-cap-demand"
        for nav in plugin["contributes"]["nav"]
    )
    assert first_nav["visible"] is False

    # 首次能力调用触发惰性激活，handler 正常返回；再次调用不重复 register
    assert runtime.invoke_capability("apphub:test-cap-demand:demo.ping", {}, False) == {"pong": True}
    assert runtime.plugin_state("test-cap-demand") == "active"
    assert runtime.invoke_capability("apphub:test-cap-demand:demo.ready", {}, False) is True
    assert read_lines(counter) == ["test-cap-demand"]
    assert runtime.invoke_capability("apphub:test-cap-demand:demo.ping", {}, False) == {"pong": True}
    assert read_lines(counter) == ["test-cap-demand"]

    # 激活后 visibleWhen 才为 true
    second_payload = runtime.list_plugins_payload()
    second_nav = next(
        nav
        for plugin in second_payload["plugins"]
        if plugin["id"] == "test-cap-demand"
        for nav in plugin["contributes"]["nav"]
    )
    assert second_nav["visible"] is True

    # FQN 不合法回 6010；未知插件/未注册能力回 6025
    with pytest.raises(AppError) as bad_fqn:
        runtime.invoke_capability("not-an-fqn", {}, False)
    assert bad_fqn.value.code == 6010
    with pytest.raises(AppError) as missing:
        runtime.invoke_capability("apphub:no-such-plugin:demo.ping", {}, False)
    assert missing.value.code == 6025
    runtime.shutdown()


def test_official_slot_on_demand_plugin_activates_on_first_http_request(tmp_path):
    from fastapi import APIRouter, FastAPI
    from fastapi.testclient import TestClient

    from apphub.adapters.inbound.pluginhost.route_slots import RouteSlotRegistry, mount_slot_routes
    from apphub.application.pluginhost.capabilities import CapabilityRegistry
    from apphub.application.pluginhost.event_bus import EventBus
    from apphub.application.pluginhost.registry import OwnerRegistry, ServiceRegistry
    from apphub.application.pluginhost.slots import SlotRegistry

    routes = RouteSlotRegistry()
    registry = OwnerRegistry(
        routes=routes,
        services=ServiceRegistry(),
        capabilities=CapabilityRegistry(),
        slots=SlotRegistry(),
        event_bus=EventBus(),
    )
    plugins_dir = tmp_path / "data" / "plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    runtime = PluginRuntime(
        host_paths={
            "config_dir": str(tmp_path / "config"),
            "data_root": str(tmp_path / "data"),
            "repo_root": str(tmp_path),
            "plugins_dir": str(plugins_dir),
        },
        profile="bare",
        packages_dir=tmp_path / "packages",
        registry=registry,
        seed_packages=False,
    )
    write_plugin(
        plugins_dir,
        "apphub-services",
        activation="on-demand",
        contributes={"capabilities": [{"object": "demo", "action": "list", "title": "demo.list"}]},
        register_code=textwrap.dedent(
            """
            from fastapi import APIRouter
            from apphub.plugin_sdk import envelope

            def register(ctx):
                router = APIRouter()

                @router.get("/")
                def list_items():
                    return envelope(data={"items": ["lazy"]})

                ctx.register_router(router, prefix="/api/services")
                ctx.register_capability(
                    {"object": "demo", "action": "list", "title": "demo.list"},
                    lambda args: {"items": ["lazy"]},
                )
                return None
            """
        ),
    )
    _enable_seed(runtime, "apphub-services")
    assert runtime.plugin_state("apphub-services") == "inactive"
    assert routes.get_official("/api/services") is None

    app = FastAPI()
    mount_slot_routes(app, registry=routes, runtime=runtime)
    with TestClient(app) as client:
        resp = client.get("/api/services", follow_redirects=False)
        assert resp.status_code == 200
        body = resp.json()
        assert body["code"] == 0 and body["data"] == {"items": ["lazy"]}
    assert runtime.plugin_state("apphub-services") == "active"
    assert runtime.invoke_capability("apphub:apphub-services:demo.list", {}, False) == {"items": ["lazy"]}
    runtime.shutdown()


def _slow_capability_code(counter_name: str, sleep_s: float) -> str:
    return textwrap.dedent(
        f"""
        import time
        from pathlib import Path

        def register(ctx):
            path = Path(ctx.host_paths["data_root"]) / {counter_name!r}
            with path.open("a", encoding="utf-8") as fh:
                fh.write(ctx.plugin_id + "\\n")
            time.sleep({sleep_s})
            ctx.register_capability(
                {{"object": "demo", "action": "ping", "title": "Ping"}},
                lambda args: {{"pong": True}},
            )
            return None
        """
    )


def test_on_demand_concurrent_capability_requests_all_succeed_and_register_once(tmp_path):
    """并发首请求打能力入口：第一个进入 activating，其余必须等待而不是回 6025；register 只跑一次。"""
    runtime, plugins_dir, _packages = make_runtime(tmp_path)
    write_plugin(
        plugins_dir,
        "test-cap-race",
        activation="on-demand",
        contributes={"capabilities": [{"object": "demo", "action": "ping", "title": "Ping"}]},
        register_code=_slow_capability_code("register-race.txt", 0.4),
    )
    _enable_seed(runtime, "test-cap-race")
    results: list[Any] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def worker() -> None:
        try:
            value = runtime.invoke_capability("apphub:test-cap-race:demo.ping", {}, False)
            with lock:
                results.append(value)
        except BaseException as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert errors == [], errors
    assert results == [{"pong": True}] * 8
    assert runtime.plugin_state("test-cap-race") == "active"
    assert read_lines(tmp_path / "data" / "register-race.txt") == ["test-cap-race"]
    runtime.shutdown()


def test_on_demand_concurrent_official_slot_requests_all_succeed_and_register_once(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from apphub.adapters.inbound.pluginhost.route_slots import RouteSlotRegistry, mount_slot_routes
    from apphub.application.pluginhost.capabilities import CapabilityRegistry
    from apphub.application.pluginhost.event_bus import EventBus
    from apphub.application.pluginhost.registry import OwnerRegistry, ServiceRegistry
    from apphub.application.pluginhost.slots import SlotRegistry

    routes = RouteSlotRegistry()
    registry = OwnerRegistry(
        routes=routes,
        services=ServiceRegistry(),
        capabilities=CapabilityRegistry(),
        slots=SlotRegistry(),
        event_bus=EventBus(),
    )
    plugins_dir = tmp_path / "data" / "plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    runtime = PluginRuntime(
        host_paths={
            "config_dir": str(tmp_path / "config"),
            "data_root": str(tmp_path / "data"),
            "repo_root": str(tmp_path),
            "plugins_dir": str(plugins_dir),
        },
        profile="bare",
        packages_dir=tmp_path / "packages",
        registry=registry,
        seed_packages=False,
    )
    write_plugin(
        plugins_dir,
        "apphub-services",
        activation="on-demand",
        register_code=textwrap.dedent(
            """
            import time
            from pathlib import Path
            from fastapi import APIRouter
            from apphub.plugin_sdk import envelope

            def register(ctx):
                marker = Path(ctx.host_paths["data_root"]) / "slot-race.txt"
                with marker.open("a", encoding="utf-8") as fh:
                    fh.write(ctx.plugin_id + "\\n")
                time.sleep(0.4)
                router = APIRouter()

                @router.get("/")
                def list_items():
                    return envelope(data={"items": ["lazy"]})

                ctx.register_router(router, prefix="/api/services")
                return None
            """
        ),
    )
    _enable_seed(runtime, "apphub-services")
    app = FastAPI()
    mount_slot_routes(app, registry=routes, runtime=runtime)
    statuses: list[tuple[int, int]] = []
    lock = threading.Lock()

    def worker() -> None:
        with TestClient(app, raise_server_exceptions=False) as client:
            resp = client.get("/api/services", follow_redirects=False)
            with lock:
                statuses.append((resp.status_code, resp.json().get("code")))

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert statuses == [(200, 0)] * 6, statuses
    assert read_lines(tmp_path / "data" / "slot-race.txt") == ["apphub-services"]
    runtime.shutdown()


def test_on_demand_official_slot_activation_does_not_block_event_loop(tmp_path):
    """async 槽位分发把同步 ensure_active（最长等 5s）放线程池：激活期间 /api/health 仍能快速返回。"""
    import asyncio
    import time

    import httpx
    from fastapi import FastAPI

    from apphub.adapters.inbound.pluginhost.route_slots import RouteSlotRegistry, mount_slot_routes
    from apphub.application.pluginhost.capabilities import CapabilityRegistry
    from apphub.application.pluginhost.event_bus import EventBus
    from apphub.application.pluginhost.registry import OwnerRegistry, ServiceRegistry
    from apphub.application.pluginhost.slots import SlotRegistry

    routes = RouteSlotRegistry()
    registry = OwnerRegistry(
        routes=routes,
        services=ServiceRegistry(),
        capabilities=CapabilityRegistry(),
        slots=SlotRegistry(),
        event_bus=EventBus(),
    )
    plugins_dir = tmp_path / "data" / "plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    runtime = PluginRuntime(
        host_paths={
            "config_dir": str(tmp_path / "config"),
            "data_root": str(tmp_path / "data"),
            "repo_root": str(tmp_path),
            "plugins_dir": str(plugins_dir),
        },
        profile="bare",
        packages_dir=tmp_path / "packages",
        registry=registry,
        seed_packages=False,
    )
    write_plugin(
        plugins_dir,
        "apphub-services",
        activation="on-demand",
        register_code=textwrap.dedent(
            """
            import time
            from fastapi import APIRouter
            from apphub.plugin_sdk import envelope

            def register(ctx):
                time.sleep(1.0)
                router = APIRouter()

                @router.get("/")
                def list_items():
                    return envelope(data={"items": ["lazy"]})

                ctx.register_router(router, prefix="/api/services")
                return None
            """
        ),
    )
    _enable_seed(runtime, "apphub-services")
    app = FastAPI()
    mount_slot_routes(app, registry=routes, runtime=runtime)

    @app.get("/api/health")
    async def health():
        return {"code": 0, "data": {"status": "ok"}}

    async def scenario() -> tuple[float, dict, dict]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            started = time.monotonic()
            slow_task = asyncio.create_task(client.get("/api/services"))
            await asyncio.sleep(0.15)
            health_resp = await client.get("/api/health")
            health_elapsed = time.monotonic() - started
            slow_resp = await slow_task
            return health_elapsed, health_resp.json(), slow_resp.json()

    health_elapsed, health_body, slow_body = asyncio.run(scenario())
    assert health_body["data"]["status"] == "ok"
    assert slow_body["code"] == 0 and slow_body["data"] == {"items": ["lazy"]}
    # 插件 register 睡 1s；事件循环若被阻塞，health 会在 ~1s 后才回来。
    assert health_elapsed < 0.6, f"/api/health 被同步激活阻塞了 {health_elapsed:.2f}s"
    runtime.shutdown()


def test_on_demand_concurrent_request_waits_when_route_bound_before_slow_init(tmp_path):
    """插件 register 先绑路由、再慢初始化：第二个并发请求不能因 router 已存在而提前进接口。"""
    import time

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from apphub.adapters.inbound.pluginhost.route_slots import RouteSlotRegistry, mount_slot_routes
    from apphub.application.pluginhost.capabilities import CapabilityRegistry
    from apphub.application.pluginhost.event_bus import EventBus
    from apphub.application.pluginhost.registry import OwnerRegistry, ServiceRegistry
    from apphub.application.pluginhost.slots import SlotRegistry

    routes = RouteSlotRegistry()
    registry = OwnerRegistry(
        routes=routes,
        services=ServiceRegistry(),
        capabilities=CapabilityRegistry(),
        slots=SlotRegistry(),
        event_bus=EventBus(),
    )
    plugins_dir = tmp_path / "data" / "plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    runtime = PluginRuntime(
        host_paths={
            "config_dir": str(tmp_path / "config"),
            "data_root": str(tmp_path / "data"),
            "repo_root": str(tmp_path),
            "plugins_dir": str(plugins_dir),
        },
        profile="bare",
        packages_dir=tmp_path / "packages",
        registry=registry,
        seed_packages=False,
    )
    write_plugin(
        plugins_dir,
        "apphub-services",
        activation="on-demand",
        register_code=textwrap.dedent(
            """
            import time
            from pathlib import Path
            from fastapi import APIRouter
            from apphub.plugin_sdk import envelope

            READY = False

            def register(ctx):
                global READY
                marker = Path(ctx.host_paths["data_root"]) / "bind-first-race.txt"
                with marker.open("a", encoding="utf-8") as fh:
                    fh.write(ctx.plugin_id + "\\n")
                router = APIRouter()

                @router.get("/")
                def list_items():
                    return envelope(data={"ready": READY})

                # 反例顺序：先绑路由（立即写注册表），再做耗时初始化
                ctx.register_router(router, prefix="/api/services")
                time.sleep(0.6)
                READY = True
                return None
            """
        ),
    )
    _enable_seed(runtime, "apphub-services")
    app = FastAPI()
    mount_slot_routes(app, registry=routes, runtime=runtime)

    first_result: dict = {}

    def first_worker() -> None:
        with TestClient(app, raise_server_exceptions=False) as client:
            resp = client.get("/api/services", follow_redirects=False)
            first_result["body"] = resp.json()

    first = threading.Thread(target=first_worker)
    first.start()
    # 等第一个请求把状态推进到 activating 且路由已被 register 提前绑定
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if runtime.plugin_state("apphub-services") == "activating" and routes.get_official("/api/services") is not None:
            break
        time.sleep(0.01)
    assert runtime.plugin_state("apphub-services") == "activating"
    assert routes.get_official("/api/services") is not None

    second_started = time.monotonic()
    with TestClient(app, raise_server_exceptions=False) as client:
        second = client.get("/api/services", follow_redirects=False).json()
    second_elapsed = time.monotonic() - second_started
    first.join(timeout=5)
    assert first_result["body"]["code"] == 0
    assert second["code"] == 0 and second["data"] == {"ready": True}
    # 必须等到初始化完成（READY=True）才返回，而不是立刻拿到 ready=False
    assert second_elapsed >= 0.25, f"第二个并发请求提前进入接口（{second_elapsed:.3f}s）"
    assert read_lines(tmp_path / "data" / "bind-first-race.txt") == ["apphub-services"]
    runtime.shutdown()
