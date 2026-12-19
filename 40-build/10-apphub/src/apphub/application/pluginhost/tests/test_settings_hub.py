"""SettingsHub：默认值、secret 剥离、指纹冲突 6035、schema 校验 6010、
`.bak` 原子写、旧键一次性迁移与凭证命名空间（计划 §4.7 / Task 1.3）。
"""

from __future__ import annotations

import json

import pytest

from apphub.adapters.outbound.credentials import Credentials
from apphub.application.pluginhost.settings_hub import SettingsHub
from apphub.application.shared.errors import (
    CODE_BAD_REQUEST,
    CODE_PLUGIN_CONFIG_CONFLICT,
    AppError,
)

DEMO_SCHEMA = {
    "fields": {
        "theme": {"type": "string", "default": "light", "maxLength": 20, "pattern": "[a-z]+"},
        "poll_s": {"type": "integer", "min": 1, "max": 60, "default": 5},
        "notify": {"type": "boolean", "default": True},
        "mode": {"type": "select", "options": ["a", "b"], "default": "a"},
        "filters": {"type": "array", "default": ["x"]},
        "api_token": {"type": "secret"},
        "custom_secret": {"type": "secret"},
    }
}


@pytest.fixture()
def setup(tmp_path):
    credentials = Credentials(tmp_path / "credentials.json")
    hub = SettingsHub(tmp_path / "plugin-data", credentials)
    hub.register_schema("demo", DEMO_SCHEMA)
    return hub, credentials, tmp_path


def settings_file(tmp_path, plugin_id: str = "demo"):
    return tmp_path / "plugin-data" / plugin_id / "settings.json"


# ---------------------------------------------------------------- 默认值补齐


def test_defaults_filled_without_writing_file(setup):
    hub, _credentials, tmp_path = setup
    snapshot = hub.get_snapshot("demo")
    assert snapshot["pluginId"] == "demo"
    assert snapshot["revision"] == 0
    assert snapshot["fingerprint"] == ""
    assert snapshot["values"] == {
        "theme": "light",
        "poll_s": 5,
        "notify": True,
        "mode": "a",
        "filters": ["x"],
        "api_token": "",
        "custom_secret": "",
    }
    assert snapshot["secrets"] == {"api_token": False, "custom_secret": False}
    assert set(snapshot["schemaDef"]) == set(DEMO_SCHEMA["fields"])
    assert not settings_file(tmp_path).exists()

    values = hub.get_values("demo")
    assert values["poll_s"] == 5
    assert values["api_token"] == ""
    # 默认对象返回副本，调用方改它不会污染 schema 默认值
    values["filters"].append("mutated")
    assert hub.get_values("demo")["filters"] == ["x"]


def test_save_only_explicit_keys_and_defaults_on_read(setup):
    hub, _credentials, tmp_path = setup
    result = hub.save("demo", {"theme": "dark"})
    assert result["revision"] == 1
    assert result["values"]["theme"] == "dark"
    assert result["values"]["poll_s"] == 5  # 读时补默认
    assert result["fingerprint"] == hub.fingerprint("demo")

    raw = json.loads(settings_file(tmp_path).read_text(encoding="utf-8"))
    assert raw["schema"] == 1
    assert raw["pluginId"] == "demo"
    assert raw["revision"] == 1
    assert raw["values"] == {"theme": "dark"}  # 只落显式写过的键


# ---------------------------------------------------------------- secret 剥离


def test_secret_fields_stripped_from_disk_and_stored_in_credentials(setup):
    hub, credentials, tmp_path = setup
    result = hub.save(
        "demo",
        {
            "theme": "dark",
            "api_token": "s3cr3t-token",
            "custom_secret": "s3cr3t-custom",
        },
    )
    # 返回值与快照只给掩码/引用状态，不回明文
    assert result["values"]["api_token"] == ""
    assert result["values"]["custom_secret"] == ""
    assert result["secrets"] == {"api_token": True, "custom_secret": True}

    disk_text = settings_file(tmp_path).read_text(encoding="utf-8")
    assert "s3cr3t-token" not in disk_text
    assert "s3cr3t-custom" not in disk_text
    raw = json.loads(disk_text)
    assert raw["values"]["api_token"] == {"credential_ref": "p-demo:api_token"}
    assert raw["values"]["custom_secret"] == {"credential_ref": "p-demo:custom_secret"}
    assert raw["values"]["theme"] == "dark"

    # 明文落在 Credentials，key 命名空间 p-<pluginId>:<field>
    assert credentials.get("p-demo:api_token") == "s3cr3t-token"
    assert credentials.get("p-demo:custom_secret") == "s3cr3t-custom"
    assert "s3cr3t-token" in (tmp_path / "credentials.json").read_text(encoding="utf-8")

    assert hub.get_values("demo")["api_token"] == ""
    assert hub.get_values("demo", include_secrets=True)["api_token"] == "s3cr3t-token"
    assert hub.credential_get("demo", "api_token") == "s3cr3t-token"

    # 空字符串表示「不改」，保留原凭据引用
    hub.save("demo", {"api_token": ""})
    assert credentials.get("p-demo:api_token") == "s3cr3t-token"
    assert hub.get_snapshot("demo")["secrets"]["api_token"] is True


def test_secret_key_name_without_schema_still_stripped(setup):
    hub, credentials, tmp_path = setup
    # 未注册 schema 的插件：仅凭键名含 password/token 也必须剥离明文
    hub.save("noschema", {"db_password": "p@ss", "plain": "ok"})
    raw = json.loads(settings_file(tmp_path, "noschema").read_text(encoding="utf-8"))
    assert raw["values"]["db_password"] == {"credential_ref": "p-noschema:db_password"}
    assert raw["values"]["plain"] == "ok"
    assert "p@ss" not in settings_file(tmp_path, "noschema").read_text(encoding="utf-8")
    assert credentials.get("p-noschema:db_password") == "p@ss"


# ---------------------------------------------------------------- 指纹冲突与 .bak


def test_fingerprint_conflict_rejects_save_with_6035(setup):
    hub, _credentials, tmp_path = setup
    first = hub.save("demo", {"theme": "dark"})
    good_fp = first["fingerprint"]
    path = settings_file(tmp_path)
    before = path.read_text(encoding="utf-8")

    with pytest.raises(AppError) as excinfo:
        hub.save("demo", {"theme": "light"}, fingerprint="deadbeef")
    assert excinfo.value.code == CODE_PLUGIN_CONFIG_CONFLICT
    assert path.read_text(encoding="utf-8") == before

    # 外部篡改后，用加载时旧指纹再次保存必须拒绝
    path.write_text(before + "\n", encoding="utf-8")
    tampered = path.read_text(encoding="utf-8")
    with pytest.raises(AppError) as excinfo:
        hub.save("demo", {"theme": "light"}, fingerprint=good_fp)
    assert excinfo.value.code == CODE_PLUGIN_CONFIG_CONFLICT
    assert path.read_text(encoding="utf-8") == tampered

    # 用当前真实指纹保存成功
    saved = hub.save("demo", {"theme": "light"}, fingerprint=hub.fingerprint("demo"))
    assert saved["values"]["theme"] == "light"
    assert saved["revision"] == 2


def test_atomic_write_creates_bak_of_previous_content(setup):
    hub, _credentials, tmp_path = setup
    hub.save("demo", {"theme": "dark"})
    path = settings_file(tmp_path)
    bak = path.with_name("settings.json.bak")
    assert not bak.exists()

    hub.save("demo", {"theme": "light"})
    assert bak.is_file()
    previous = json.loads(bak.read_text(encoding="utf-8"))
    assert previous["revision"] == 1
    assert previous["values"]["theme"] == "dark"
    current = json.loads(path.read_text(encoding="utf-8"))
    assert current["revision"] == 2
    assert current["values"]["theme"] == "light"
    # 临时文件不残留
    assert not path.with_name(".settings.json.tmp").exists()


# ---------------------------------------------------------------- schema 校验 6010


@pytest.mark.parametrize(
    ("patch", "field"),
    [
        ({"poll_s": 0}, "poll_s"),
        ({"poll_s": 61}, "poll_s"),
        ({"poll_s": "5"}, "poll_s"),
        ({"poll_s": 1.5}, "poll_s"),
        ({"poll_s": True}, "poll_s"),
        ({"notify": "yes"}, "notify"),
        ({"mode": "c"}, "mode"),
        ({"theme": "DARK"}, "theme"),
        ({"theme": "x" * 21}, "theme"),
        ({"theme": 1}, "theme"),
        ({"filters": "not-list"}, "filters"),
        ({"unknown_field": 1}, "unknown_field"),
    ],
)
def test_schema_validation_out_of_range_returns_6010(setup, patch, field):
    hub, _credentials, tmp_path = setup
    before_revision = hub.get_snapshot("demo")["revision"]
    with pytest.raises(AppError) as excinfo:
        hub.save("demo", patch)
    assert excinfo.value.code == CODE_BAD_REQUEST
    assert excinfo.value.field == field
    assert hub.get_snapshot("demo")["revision"] == before_revision
    assert not settings_file(tmp_path).exists()


def test_patch_must_be_dict(setup):
    hub, _credentials, _tmp_path = setup
    with pytest.raises(AppError) as excinfo:
        hub.save("demo", ["not-a-dict"])
    assert excinfo.value.code == CODE_BAD_REQUEST


# ---------------------------------------------------------------- 旧键一次性迁移


def test_legacy_keys_migrate_once_without_double_write(setup, tmp_path):
    hub, _credentials, _tmp = setup
    hub.register_schema(
        "theme",
        {
            "fields": {
                "app_title": {"type": "string", "default": "部署中枢"},
                "tick_interval_s": {"type": "integer", "min": 1, "max": 3600, "default": 10},
            }
        },
    )
    legacy = tmp_path / "console-settings.json"
    legacy_text = json.dumps(
        {"app_title": "我的部署中枢", "tick_interval_s": 30, "other": "keep"},
        ensure_ascii=False,
        indent=2,
    )
    legacy.write_text(legacy_text, encoding="utf-8")

    mapping = {"app_title": "app_title", "tick_interval_s": "tick_interval_s"}
    migrated = hub.migrate_from_legacy("theme", mapping, legacy)
    assert migrated == {"app_title": "我的部署中枢", "tick_interval_s": 30}
    snapshot = hub.get_snapshot("theme")
    assert snapshot["values"]["app_title"] == "我的部署中枢"
    assert snapshot["values"]["tick_interval_s"] == 30

    # 绝不回写旧文件：旧文件内容原封不动（保留作为回滚保险）
    assert legacy.read_text(encoding="utf-8") == legacy_text

    # 第二次迁移不再重复写（新设置里已有该键）；即使旧键后来变了也不覆盖
    legacy.write_text(json.dumps({"app_title": "新名字", "tick_interval_s": 99}), encoding="utf-8")
    assert hub.migrate_from_legacy("theme", mapping, legacy) == {}
    assert hub.get_snapshot("theme")["values"]["app_title"] == "我的部署中枢"
    assert hub.get_snapshot("theme")["values"]["tick_interval_s"] == 30


def test_legacy_migration_missing_or_invalid_source_is_noop(setup, tmp_path):
    hub, _credentials, tmp_path = setup
    missing = tmp_path / "missing.json"
    assert hub.migrate_from_legacy("demo", {"theme": "theme"}, missing) == {}

    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert hub.migrate_from_legacy("demo", {"theme": "theme"}, bad) == {}

    # 旧文件里没有对应非空值时也不迁
    legacy = tmp_path / "legacy.json"
    legacy.write_text(json.dumps({"theme": None, "other": 1}), encoding="utf-8")
    assert hub.migrate_from_legacy("demo", {"theme": "theme"}, legacy) == {}


# ---------------------------------------------------------------- 凭证命名空间


def test_plugin_credential_helpers_use_namespaced_keys(setup):
    hub, credentials, _tmp_path = setup
    hub.credential_set("demo", "repo_token", "abc123")
    assert credentials.get("p-demo:repo_token") == "abc123"
    assert hub.credential_get("demo", "repo_token") == "abc123"

    hub.credential_delete("demo", "repo_token")
    assert credentials.get("p-demo:repo_token") == ""
    assert hub.credential_get("demo", "repo_token") == ""

    # 不同插件同名 ref 互不覆盖
    hub.credential_set("demo", "token", "v-demo")
    hub.credential_set("other", "token", "v-other")
    assert hub.credential_get("demo", "token") == "v-demo"
    assert hub.credential_get("other", "token") == "v-other"
