"""`manifest.json` 严格校验（计划 §4.2 字段表 / Task 1.1）。

覆盖：schema、id 正则与长度、semver、entries 路径越界与文件存在、web 必须在
web/ 子树、contributes 白名单、nav/routes/settingsTabs/slots/capabilities
各字段校验、核心槽 replace/block/hide 报 6030、FQN 正则与目录名核对。
"""

from __future__ import annotations

import json

import pytest

from apphub.application.pluginhost import model as M
from apphub.application.pluginhost.manifest import (
    is_valid_fqn,
    load_manifest_file,
    parse_manifest,
)
from apphub.application.shared.errors import (
    CODE_PLUGIN_CONFLICT,
    CODE_PLUGIN_MANIFEST,
    AppError,
)


def base_raw(**overrides) -> dict:
    raw = {
        "schema": 1,
        "id": "demo",
        "name": "演示插件",
        "version": "1.0.0",
        "apiVersion": "1",
        "entries": {"python": "py/apphub_demo_lib/plugin.py"},
    }
    raw.update(overrides)
    return raw


def parse_ok(raw: dict, **kwargs) -> M.PluginManifest:
    kwargs.setdefault("check_entry_files", False)
    return parse_manifest(raw, **kwargs)


def expect_manifest_error(raw: dict, *, code: int = CODE_PLUGIN_MANIFEST, **kwargs) -> AppError:
    kwargs.setdefault("check_entry_files", False)
    with pytest.raises(AppError) as excinfo:
        parse_manifest(raw, **kwargs)
    assert excinfo.value.code == code
    return excinfo.value


def write_file(path, text: str = "# demo\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# ---------------------------------------------------------------- 基础字段


def test_minimal_manifest_and_defaults():
    manifest = parse_ok(base_raw())
    assert manifest.schema == 1
    assert manifest.id == "demo"
    assert manifest.version == "1.0.0"
    assert manifest.api_version == "1"
    assert manifest.activation == "startup"
    assert manifest.entries == {"python": "py/apphub_demo_lib/plugin.py"}
    assert manifest.python_entry == "py/apphub_demo_lib/plugin.py"
    assert manifest.web_entry == ""
    assert manifest.contributes == {}
    assert manifest.requires == {}
    assert manifest.permissions == ()
    assert manifest.dir_name == "demo@1.0.0"
    assert manifest.api_major == "1"
    assert manifest.fqn("app", "list") == "apphub:demo:app.list"


@pytest.mark.parametrize("schema", [None, 0, 2, "1", True, False, 1.0])
def test_schema_must_be_int_one(schema):
    raw = base_raw()
    if schema is None:
        raw.pop("schema")
    else:
        raw["schema"] = schema
    expect_manifest_error(raw)


@pytest.mark.parametrize(
    "plugin_id",
    [
        "a",
        "ab",
        "a1",
        "apphub-services",
        "a-b-c",
        "plugin123-abc456",
        "a" + "b" * 63,
    ],
)
def test_id_regex_valid(plugin_id):
    assert parse_ok(base_raw(id=plugin_id)).id == plugin_id


@pytest.mark.parametrize(
    "plugin_id",
    [
        "",
        " ",
        "Demo",
        "demo_app",
        "-demo",
        "demo-",
        "1demo",
        "demo--x",
        "demo x",
        "demo.x",
        "a" + "b" * 64,
    ],
)
def test_id_regex_and_length_invalid(plugin_id):
    expect_manifest_error(base_raw(id=plugin_id))


def test_name_required_and_length():
    expect_manifest_error(base_raw(name=""))
    expect_manifest_error(base_raw(name="x" * 41))
    raw = base_raw()
    raw.pop("name")
    expect_manifest_error(raw)
    assert parse_ok(base_raw(name="x" * 40)).name == "x" * 40


@pytest.mark.parametrize("version", ["1.0.0", "10.20.30", "1.0.0-pre.1", "2.3.4-beta.1"])
def test_semver_valid(version):
    assert parse_ok(base_raw(version=version)).version == version


@pytest.mark.parametrize("version", ["1.0", "1.0.0.0", "v1.0.0", "1.0.0-", "01.0", "", None])
def test_semver_invalid(version):
    expect_manifest_error(base_raw(version=version))


def test_api_version_required_and_major_shape():
    for bad in (None, "", "x1", "1.x"):
        if bad == "1.x":
            # 允许带次版本，由 loader_plan 判兼容；这里只要求以主版本号开头
            assert parse_ok(base_raw(apiVersion=bad)).api_version == "1.x"
            continue
        expect_manifest_error(base_raw(apiVersion=bad))
    assert parse_ok(base_raw(apiVersion="1.2")).api_major == "1"


def test_activation_values():
    assert parse_ok(base_raw(activation="startup")).activation == "startup"
    assert parse_ok(base_raw(activation="on-demand")).activation == "on-demand"
    for bad in ("lazy", "", None, 1):
        expect_manifest_error(base_raw(activation=bad))


# ---------------------------------------------------------------- entries


def test_entries_requires_dict_and_at_least_one_known_key():
    for entries in (None, [], {}, {"other": "x.py"}, {"python": None}, {"web": None}):
        expect_manifest_error(base_raw(entries=entries))


def test_entries_accepts_python_and_web():
    manifest = parse_ok(
        base_raw(entries={"python": "py/apphub_demo_lib/plugin.py", "web": "web/index.mjs"})
    )
    assert manifest.python_entry == "py/apphub_demo_lib/plugin.py"
    assert manifest.web_entry == "web/index.mjs"


@pytest.mark.parametrize(
    "path",
    [
        "/abs/plugin.py",
        "\\abs\\plugin.py",
        "C:/abs/plugin.py",
        "c:\\abs\\plugin.py",
        "../plugin.py",
        "py/../plugin.py",
        "py/apphub_demo_lib/../../plugin.py",
        "py//apphub_demo_lib/plugin.py",
        "py/apphub_demo_lib/plugin.py\x00",
    ],
)
def test_entries_rejects_absolute_and_parent_paths(path):
    expect_manifest_error(base_raw(entries={"python": path}))


@pytest.mark.parametrize("path", ["plugin.py", "py/plugin.txt", "src/plugin.py", "py/"])
def test_entries_python_must_be_under_py(path):
    expect_manifest_error(base_raw(entries={"python": path}))


@pytest.mark.parametrize("path", ["index.mjs", "web", "assets/index.mjs", "/web/index.mjs"])
def test_entries_web_must_be_inside_web_subtree(path):
    expect_manifest_error(base_raw(entries={"web": path}))


def test_entries_files_checked_when_package_dir_given(tmp_path):
    package_dir = tmp_path / "demo@1.0.0"
    package_dir.mkdir()
    raw = base_raw(entries={"python": "py/apphub_demo_lib/plugin.py", "web": "web/index.mjs"})

    # 目录存在但入口文件暂缺 → 6027
    expect_manifest_error(raw, package_dir=package_dir, check_entry_files=True)

    write_file(package_dir / "py" / "apphub_demo_lib" / "plugin.py")
    # 仍缺 web 入口 → 仍应报 6027
    expect_manifest_error(raw, package_dir=package_dir, check_entry_files=True)

    write_file(package_dir / "web" / "index.mjs", "export default {}\n")
    manifest = parse_manifest(raw, package_dir=package_dir, dir_name="demo@1.0.0")
    assert manifest.package_dir == package_dir

    # check_entry_files=False 只校验路径形状，不碰磁盘
    parse_manifest(raw, package_dir=tmp_path / "not-created", check_entry_files=False)


def test_entries_web_only_plugin_valid(tmp_path):
    package_dir = tmp_path / "demo@1.0.0"
    write_file(package_dir / "web" / "index.mjs", "export default {}\n")
    manifest = parse_manifest(
        base_raw(entries={"web": "web/index.mjs"}),
        package_dir=package_dir,
        dir_name="demo@1.0.0",
    )
    assert manifest.python_entry == ""
    assert manifest.web_entry == "web/index.mjs"


# ---------------------------------------------------------------- requires / permissions


def test_requires_valid_and_invalid():
    manifest = parse_ok(
        base_raw(requires={"apiVersion": "1", "plugins": {"apphub-services": ">=1.0.0"}})
    )
    assert manifest.plugin_requires() == {"apphub-services": ">=1.0.0"}
    assert parse_ok(base_raw(requires=None)).requires == {}

    for bad in (
        {"apiVersion": ""},
        {"apiVersion": 1},
        {"plugins": []},
        {"plugins": {"Bad_Id": ">=1.0.0"}},
        {"plugins": {"demo": ""}},
        {"plugins": {"demo": 1}},
    ):
        expect_manifest_error(base_raw(requires=bad))
    expect_manifest_error(base_raw(requires={"unknown": 1}))
    expect_manifest_error(base_raw(requires=[]))


def test_permissions_whitelist():
    manifest = parse_ok(base_raw(permissions=["process.manage", "net.outbound"]))
    assert manifest.permissions == ("process.manage", "net.outbound")
    expect_manifest_error(base_raw(permissions=["root"]))
    expect_manifest_error(base_raw(permissions="process.manage"))
    expect_manifest_error(base_raw(permissions=[1]))


# ---------------------------------------------------------------- contributes 白名单


def test_contributes_unknown_key_rejected():
    expect_manifest_error(base_raw(contributes={"widgets": []}))
    expect_manifest_error(base_raw(contributes=[]))
    assert parse_ok(base_raw(contributes=None)).contributes == {}


# ---------------------------------------------------------------- nav


def test_nav_valid_and_to_dict():
    raw = base_raw(
        contributes={
            "nav": [
                {
                    "path": "/demo",
                    "label": "演示",
                    "icon": "Star",
                    "group": "tools",
                    "order": 20,
                    "visibleWhen": {"capability": "apphub:demo:app.list"},
                }
            ]
        }
    )
    manifest = parse_ok(raw)
    nav = manifest.nav[0]
    assert nav.path == "/demo"
    assert nav.label == "演示"
    assert nav.visible_when == "apphub:demo:app.list"
    assert nav.to_dict()["visibleWhen"] == {"capability": "apphub:demo:app.list"}


@pytest.mark.parametrize(
    "item",
    [
        {"path": "demo", "label": "x"},
        {"path": "/settings", "label": "x"},
        {"path": "/demo"},
        {"path": "/demo", "label": ""},
        {"path": "/demo", "label": "x", "icon": 1},
        {"path": "/demo", "label": "x", "group": 1},
        {"path": "/demo", "label": "x", "order": "1"},
        {"path": "/demo", "label": "x", "order": True},
        {"path": "/demo", "label": "x", "extra": 1},
        {"path": "/demo", "label": "x", "visibleWhen": "apphub:demo:a.b"},
        {"path": "/demo", "label": "x", "visibleWhen": {"capability": "apphub:demo:a.b", "x": 1}},
        {"path": "/demo", "label": "x", "visibleWhen": {"capability": "demo:a.b"}},
        "not-an-object",
    ],
)
def test_nav_field_validation(item):
    expect_manifest_error(base_raw(contributes={"nav": [item]}))


# ---------------------------------------------------------------- routes


def test_routes_valid_defaults_and_modes():
    manifest = parse_ok(
        base_raw(
            contributes={
                "routes": [
                    {"path": "/demo", "title": "演示", "keywords": ["a", "b"], "replaces": "/events"},
                    {"path": "/demo-mount", "title": "挂载", "mode": "mount", "keepAlive": True},
                    {
                        "path": "/demo-custom",
                        "title": "自定义",
                        "mode": "component",
                        "componentExport": "Entry",
                    },
                ]
            }
        )
    )
    first, second, third = manifest.routes
    assert first.mode == "component" and first.component_export == "default"
    assert first.keywords == ("a", "b") and first.replaces == "/events"
    assert second.mode == "mount" and second.component_export == "mount" and second.keep_alive is True
    assert third.component_export == "Entry"
    assert first.to_dict()["keepAlive"] is False


@pytest.mark.parametrize(
    "item",
    [
        {"path": "demo", "title": "x"},
        {"path": "/settings", "title": "x"},
        {"path": "/demo"},
        {"path": "/demo", "title": ""},
        {"path": "/demo", "title": "x", "keywords": 1},
        {"path": "/demo", "title": "x", "keywords": ["ok", 1]},
        {"path": "/demo", "title": "x", "mode": "lazy"},
        {"path": "/demo", "title": "x", "componentExport": ""},
        {"path": "/demo", "title": "x", "keepAlive": "yes"},
        {"path": "/demo", "title": "x", "replaces": "events"},
        {"path": "/demo", "title": "x", "replaces": "/settings"},
        {"path": "/demo", "title": "x", "entry": "x"},
    ],
)
def test_routes_field_validation(item):
    expect_manifest_error(base_raw(contributes={"routes": [item]}))


# ---------------------------------------------------------------- settingsTabs


def test_settings_tabs_valid_schema_or_component():
    manifest = parse_ok(
        base_raw(
            contributes={
                "settingsTabs": [
                    {
                        "id": "demo",
                        "title": "演示设置",
                        "order": 10,
                        "schema": {"fields": {"theme": {"type": "string", "default": "light"}}},
                    }
                ]
            }
        )
    )
    tab = manifest.settings_tabs[0]
    assert tab.id == "demo"
    assert tab.component_export == ""
    assert tab.schema is not None
    assert tab.to_dict()["schema"]["fields"]["theme"]["default"] == "light"

    custom = parse_ok(
        base_raw(
            contributes={
                "settingsTabs": [
                    {"id": "demo", "title": "演示设置", "mode": "mount", "componentExport": "mountTab"}
                ]
            }
        )
    ).settings_tabs[0]
    assert custom.mode == "mount" and custom.component_export == "mountTab"


def test_settings_tabs_at_most_one_and_id_must_equal_plugin_id():
    item = {"id": "demo", "title": "设置", "componentExport": "default"}
    expect_manifest_error(base_raw(contributes={"settingsTabs": [item, item]}))
    expect_manifest_error(
        base_raw(contributes={"settingsTabs": [{**item, "id": "other"}]})
    )
    expect_manifest_error(
        base_raw(contributes={"settingsTabs": [{"id": "demo", "title": "设置"}]})
    )


@pytest.mark.parametrize(
    "item",
    [
        {"id": "demo", "title": ""},
        {"id": "demo", "title": "x", "icon": 1},
        {"id": "demo", "title": "x", "order": "1"},
        {"id": "demo", "title": "x", "mode": "lazy", "componentExport": "default"},
        {"id": "demo", "title": "x", "componentExport": 1},
        {"id": "demo", "title": "x", "componentExport": "  "},
        {"id": "demo", "title": "x", "componentExport": "default", "schema": []},
        {"id": "demo", "title": "x", "componentExport": "default", "extra": 1},
    ],
)
def test_settings_tabs_field_validation(item):
    expect_manifest_error(base_raw(contributes={"settingsTabs": [item]}))


# ---------------------------------------------------------------- slots


def test_slots_five_modes_and_defaults():
    manifest = parse_ok(
        base_raw(
            contributes={
                "slots": [
                    {"slot": "shell.topbar.status", "mode": "append"},
                    {"slot": "shell.topbar.actions", "mode": "prepend", "entryMode": "mount"},
                    {"slot": "shell.welcome", "mode": "replace", "priority": 50},
                    {"slot": "shell.welcome", "mode": "block"},
                    {"slot": "shell.welcome", "mode": "hide"},
                ]
            }
        )
    )
    append, prepend, replace, block, hide = manifest.slots
    assert append.mode == "append" and append.entry_mode == "component"
    assert append.component_export == "default" and append.priority == 100
    assert prepend.mode == "prepend" and prepend.entry_mode == "mount"
    assert prepend.component_export == "mount"
    assert replace.mode == "replace" and replace.priority == 50
    assert block.mode == "block" and block.component_export == "default"
    assert hide.mode == "hide" and hide.component_export == "" and hide.entry_mode == "component"


@pytest.mark.parametrize(
    "item",
    [
        {"slot": "unknown.slot", "mode": "append"},
        {"slot": "shell.topbar.status"},
        {"slot": "shell.topbar.status", "mode": "upsert"},
        {"slot": "shell.topbar.status", "mode": "append", "priority": "1"},
        {"slot": "shell.topbar.status", "mode": "append", "entryMode": "iframe"},
        {"slot": "shell.topbar.status", "mode": "append", "componentExport": ""},
        {"slot": "shell.topbar.status", "mode": "append", "componentExport": "  "},
        {"slot": "shell.topbar.status", "mode": "append", "extra": 1},
    ],
)
def test_slots_field_validation(item):
    expect_manifest_error(base_raw(contributes={"slots": [item]}))


@pytest.mark.parametrize("mode", ["replace", "block", "hide"])
@pytest.mark.parametrize("slot", sorted(M.CORE_SLOTS))
def test_core_slots_reject_replace_block_hide_with_6030(slot, mode):
    raw = base_raw(contributes={"slots": [{"slot": slot, "mode": mode}]})
    exc = expect_manifest_error(raw, code=CODE_PLUGIN_CONFLICT)
    assert "核心槽" in exc.message


@pytest.mark.parametrize("mode", ["append", "prepend"])
@pytest.mark.parametrize("slot", sorted(M.CORE_SLOTS))
def test_core_slots_allow_append_prepend(slot, mode):
    raw = base_raw(contributes={"slots": [{"slot": slot, "mode": mode}]})
    assert parse_ok(raw).slots[0].mode == mode


# ---------------------------------------------------------------- capabilities 与 FQN


def test_capabilities_valid_and_roundtrip():
    manifest = parse_ok(
        base_raw(
            contributes={
                "capabilities": [
                    {
                        "object": "app",
                        "action": "remove-install",
                        "title": "卸载",
                        "description": "移除应用安装",
                        "dangerous": True,
                    },
                    {"object": "repo", "action": "get-settings"},
                ]
            }
        )
    )
    first, second = manifest.capabilities
    assert first.dangerous is True
    assert first.to_dict()["action"] == "remove-install"
    assert second.dangerous is False
    assert manifest.capability_fqns() == {
        "apphub:demo:app.remove-install",
        "apphub:demo:repo.get-settings",
    }


@pytest.mark.parametrize(
    "item",
    [
        {"object": "App", "action": "list"},
        {"object": "app", "action": "List"},
        {"object": "app_x", "action": "list"},
        {"object": "app", "action": "list_x"},
        {"object": "", "action": "list"},
        {"object": "app", "action": ""},
        {"object": "app-", "action": "list"},
        {"object": "app", "action": "list", "dangerous": 1},
        {"object": "app", "action": "list", "dangerous": "true"},
        {"object": "app", "action": "list", "title": 1},
        {"object": "app", "action": "list", "surface": "http"},
        {"object": "app", "action": "list", "entry": "x"},
    ],
)
def test_capabilities_field_validation(item):
    expect_manifest_error(base_raw(contributes={"capabilities": [item]}))


def test_capabilities_duplicate_object_action_rejected():
    raw = base_raw(
        contributes={
            "capabilities": [
                {"object": "app", "action": "list"},
                {"object": "app", "action": "list"},
            ]
        }
    )
    expect_manifest_error(raw)


@pytest.mark.parametrize(
    "fqn",
    [
        "apphub:demo:app.list",
        "apphub:apphub-services:service.list",
        "apphub:apphub-apps:app.remove-install",
        "apphub:apphub-apps:repo.get-settings",
        "apphub:a:publish.create-share",
    ],
)
def test_fqn_valid(fqn):
    assert is_valid_fqn(fqn) is True


@pytest.mark.parametrize(
    "fqn",
    [
        "",
        "app:demo:app.list",
        "apphub:Demo:app.list",
        "apphub:demo:app",
        "apphub:demo:app.list.extra",
        "apphub:demo::list",
        "apphub:demo:app_x.list",
        "apphub:demo:app.list_x",
        "apphub:demo:app.list:extra",
        "apphub::app.list",
        "apphub:demo:app.",
        "apphub:demo:.list",
        None,
    ],
)
def test_fqn_invalid(fqn):
    assert is_valid_fqn(fqn) is False


def test_nav_visible_when_requires_valid_fqn():
    raw = base_raw(
        contributes={
            "nav": [
                {"path": "/x", "label": "x", "visibleWhen": {"capability": "apphub:bad:no"}}
            ]
        }
    )
    expect_manifest_error(raw)


# ---------------------------------------------------------------- 目录名与 load_manifest_file


def test_dir_name_must_equal_id_and_version():
    raw = base_raw()
    assert parse_ok(raw, dir_name="demo@1.0.0").id == "demo"
    expect_manifest_error(raw, dir_name="demo@2.0.0")
    expect_manifest_error(raw, dir_name="other@1.0.0")
    expect_manifest_error(raw, dir_name="demo")


def test_load_manifest_file_and_directory_check(tmp_path):
    good_dir = tmp_path / "demo@1.0.0"
    write_file(good_dir / "py" / "apphub_demo_lib" / "plugin.py")
    raw = base_raw(entries={"python": "py/apphub_demo_lib/plugin.py"})
    manifest_path = good_dir / "manifest.json"
    manifest_path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

    loaded = load_manifest_file(manifest_path)
    assert loaded.id == "demo"
    assert loaded.package_dir == good_dir

    # 目录名不一致：load_manifest_file 默认用父目录名核对
    wrong_dir = tmp_path / "wrong@1.0.0"
    write_file(wrong_dir / "py" / "apphub_demo_lib" / "plugin.py")
    wrong_manifest = wrong_dir / "manifest.json"
    wrong_manifest.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(AppError) as excinfo:
        load_manifest_file(wrong_manifest)
    assert excinfo.value.code == CODE_PLUGIN_MANIFEST

    # 显式 dir_name 覆盖目录名核对（用于临时解压目录）
    assert load_manifest_file(wrong_manifest, dir_name="demo@1.0.0").id == "demo"


def test_load_manifest_file_missing_or_invalid_json(tmp_path):
    with pytest.raises(AppError) as excinfo:
        load_manifest_file(tmp_path / "missing" / "manifest.json")
    assert excinfo.value.code == CODE_PLUGIN_MANIFEST

    bad_dir = tmp_path / "demo@1.0.0"
    bad_dir.mkdir()
    bad = bad_dir / "manifest.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(AppError) as excinfo:
        load_manifest_file(bad)
    assert excinfo.value.code == CODE_PLUGIN_MANIFEST


def test_manifest_to_public_dict():
    public = parse_ok(
        base_raw(
            requires={"apiVersion": "1", "plugins": {"apphub-services": ">=1.0.0"}},
            permissions=["net.outbound"],
        )
    ).to_public_dict()
    assert public["id"] == "demo"
    assert public["entries"] == {"python": "py/apphub_demo_lib/plugin.py"}
    assert public["permissions"] == ["net.outbound"]
    assert public["requires"]["plugins"] == {"apphub-services": ">=1.0.0"}
