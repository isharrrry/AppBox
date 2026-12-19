"""apphub.yaml 清单解析与校验：合法转换、冲突、越界、禁止 shell 等。"""

from __future__ import annotations

import pytest

from apphub_apps_lib.deployments import manifest as manifest_mod
from apphub.application.shared.errors import CODE_DEPLOY_MANIFEST, AppError

VALID_YAML = """\
schemaVersion: 1
appId: demo
version: "1.2.0"
entry: bin/demo.exe
services:
  - id: api
    label: Demo API
    group: 应用服务
    default_mode: run
    watchdog: false
    modes:
      run:
        executable: bin/demo.exe
        args: ["--port", "8080"]
        cwd: .
        ports: [8080]
        url: http://127.0.0.1:8080
        env: {DEMO_MODE: prod}
      debug:
        executable: bin/demo.exe
        args: ["--debug"]
        cwd: bin
"""


@pytest.fixture()
def bundle_root(tmp_path):
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "demo.exe").write_bytes(b"MZ fake")
    return tmp_path


def _write(root, text, name="apphub.yaml"):
    (root / name).write_text(text, encoding="utf-8")


def test_parse_valid_manifest_maps_to_service_spec(bundle_root):
    _write(bundle_root, VALID_YAML)
    parsed = manifest_mod.load_bundle_manifest(bundle_root)

    assert parsed is not None
    assert parsed.app_id == "demo"
    assert parsed.version == "1.2.0"
    assert parsed.entry == "bin/demo.exe"
    assert [service.id for service in parsed.services] == ["api"]

    bundle = parsed.service("api")
    assert bundle is not None
    assert bundle.default_mode == "run"
    assert set(bundle.modes) == {"run", "debug"}

    spec = parsed.to_service_spec(bundle)
    assert spec.id == "app-demo-api"
    assert spec.label == "Demo API"
    assert spec.group == "应用服务"
    assert spec.managed_by_app == "demo"
    assert spec.watchdog is False
    mode = spec.modes["run"]
    assert mode.executable == str((bundle_root / "bin" / "demo.exe").resolve())
    assert mode.cmd == ""
    assert mode.args == ("--port", "8080")
    assert mode.cwd == str(bundle_root.resolve())
    assert mode.ports == (8080,)
    assert mode.url == "http://127.0.0.1:8080"
    assert mode.env == {"DEMO_MODE": "prod"}
    # 托管服务一律结构化启动且不继承控制台环境（防令牌泄露）
    assert mode.inherit_env is False
    debug = spec.modes["debug"]
    assert debug.cwd == str((bundle_root / "bin").resolve())


def test_yml_alias_and_conflict_when_both_exist(bundle_root):
    _write(bundle_root, VALID_YAML, name="apphub.yml")
    parsed = manifest_mod.load_bundle_manifest(bundle_root)
    assert parsed is not None
    assert parsed.services[0].id == "api"

    _write(bundle_root, VALID_YAML, name="apphub.yaml")
    with pytest.raises(AppError) as info:
        manifest_mod.load_bundle_manifest(bundle_root)
    assert info.value.code == CODE_DEPLOY_MANIFEST
    assert "同时存在" in info.value.message


def test_no_manifest_returns_none(tmp_path):
    assert manifest_mod.load_bundle_manifest(tmp_path) is None
    assert manifest_mod.find_manifest_path(tmp_path) is None


@pytest.mark.parametrize(
    "text",
    [
        "appId: demo\nversion: '1'\nservices: []\n",
        "schemaVersion: 2\nappId: demo\nversion: '1'\nservices: []\n",
        "schemaVersion: 1\nversion: '1'\nservices: []\n",
        "schemaVersion: 1\nappId: demo\nservices: []\n",
        "schemaVersion: 1\nappId: demo\nversion: '1'\n",
        "schemaVersion: 1\nappId: demo\nversion: '1'\nservices: {}\n",
        "- not-a-mapping\n",
    ],
)
def test_invalid_schema_fields_rejected(bundle_root, text):
    _write(bundle_root, text)
    with pytest.raises(AppError) as info:
        manifest_mod.load_bundle_manifest(bundle_root)
    assert info.value.code == CODE_DEPLOY_MANIFEST


def test_duplicate_service_id_rejected(bundle_root):
    _write(
        bundle_root,
        """\
schemaVersion: 1
appId: demo
version: "1"
services:
  - id: api
    modes:
      run: {executable: bin/demo.exe}
  - id: api
    modes:
      run: {executable: bin/demo.exe}
""",
    )
    with pytest.raises(AppError) as info:
        manifest_mod.load_bundle_manifest(bundle_root)
    assert info.value.code == CODE_DEPLOY_MANIFEST
    assert "重复" in info.value.message


def test_empty_modes_and_missing_executable_rejected(bundle_root):
    _write(
        bundle_root,
        """\
schemaVersion: 1
appId: demo
version: "1"
services:
  - id: api
    modes: {}
""",
    )
    with pytest.raises(AppError) as info:
        manifest_mod.load_bundle_manifest(bundle_root)
    assert "modes" in info.value.message

    _write(
        bundle_root,
        """\
schemaVersion: 1
appId: demo
version: "1"
services:
  - id: api
    modes:
      run: {args: ["x"]}
""",
    )
    with pytest.raises(AppError) as info:
        manifest_mod.load_bundle_manifest(bundle_root)
    assert "executable" in info.value.message


@pytest.mark.parametrize(
    "mode_block",
    [
        "run: {cmd: echo hi, modes_ok: true, executable: bin/demo.exe}",
        "run: {shell: true, executable: bin/demo.exe}",
    ],
)
def test_cmd_and_shell_are_forbidden(bundle_root, mode_block):
    _write(
        bundle_root,
        f"""\
schemaVersion: 1
appId: demo
version: "1"
services:
  - id: api
    modes:
      {mode_block}
""",
    )
    with pytest.raises(AppError) as info:
        manifest_mod.load_bundle_manifest(bundle_root)
    assert info.value.code == CODE_DEPLOY_MANIFEST
    assert "禁止" in info.value.message


@pytest.mark.parametrize(
    "executable",
    ["../outside.exe", "C:/Windows/system32/cmd.exe", "/usr/bin/env", "..\\outside.exe"],
)
def test_executable_outside_bundle_rejected(bundle_root, executable):
    _write(
        bundle_root,
        f"""\
schemaVersion: 1
appId: demo
version: "1"
services:
  - id: api
    modes:
      run: {{executable: "{executable}"}}
""",
    )
    with pytest.raises(AppError) as info:
        manifest_mod.load_bundle_manifest(bundle_root)
    assert info.value.code == CODE_DEPLOY_MANIFEST


def test_cwd_outside_bundle_rejected(bundle_root):
    _write(
        bundle_root,
        """\
schemaVersion: 1
appId: demo
version: "1"
services:
  - id: api
    modes:
      run:
        executable: bin/demo.exe
        cwd: ../..
""",
    )
    with pytest.raises(AppError) as info:
        manifest_mod.load_bundle_manifest(bundle_root)
    assert info.value.code == CODE_DEPLOY_MANIFEST


@pytest.mark.parametrize("ports", ["[70000]", "[0]", "[-1]", "['abc']", "[true]"])
def test_invalid_ports_rejected(bundle_root, ports):
    _write(
        bundle_root,
        f"""\
schemaVersion: 1
appId: demo
version: "1"
services:
  - id: api
    modes:
      run:
        executable: bin/demo.exe
        ports: {ports}
""",
    )
    with pytest.raises(AppError) as info:
        manifest_mod.load_bundle_manifest(bundle_root)
    assert info.value.code == CODE_DEPLOY_MANIFEST


def test_default_mode_must_exist(bundle_root):
    _write(
        bundle_root,
        """\
schemaVersion: 1
appId: demo
version: "1"
services:
  - id: api
    default_mode: nope
    modes:
      run: {executable: bin/demo.exe}
""",
    )
    with pytest.raises(AppError) as info:
        manifest_mod.load_bundle_manifest(bundle_root)
    assert "default_mode" in info.value.message


def test_fingerprint_stable_for_same_definition(bundle_root):
    _write(bundle_root, VALID_YAML)
    first = manifest_mod.load_bundle_manifest(bundle_root)
    second = manifest_mod.load_bundle_manifest(bundle_root)
    assert first is not None and second is not None
    assert first.fingerprint == second.fingerprint
    assert len(first.fingerprint) == 64
