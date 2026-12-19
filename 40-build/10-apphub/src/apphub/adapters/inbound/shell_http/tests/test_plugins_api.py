"""壳插件管理 API 测试（计划 Task 1.4 / 2.4）。

用 fake runtime 覆盖 `/api/plugins*` 与 `/api/capabilities/invoke`，不依赖真实
`PluginRuntime`；设置保存用真实 `SettingsHub`（临时目录）验证 JSON 补丁契约。
所有请求都 `follow_redirects=False`，确保接口不产生 307。
"""

from __future__ import annotations

import copy
from pathlib import Path

from fastapi.testclient import TestClient

from apphub.adapters.inbound.shell_http import create_shell_app
from apphub.adapters.outbound.console_settings import ConsoleSettingsStore
from apphub.adapters.outbound.credentials import Credentials
from apphub.application.pluginhost.capabilities import CapabilityRegistry
from apphub.application.pluginhost.settings_hub import SettingsHub
from apphub.application.shared.errors import (
    CODE_BAD_REQUEST,
    CODE_PLUGIN_CONFIG_CONFLICT,
    CODE_PLUGIN_NOT_ENABLED,
    CODE_PLUGIN_NOT_FOUND,
    CODE_UNAUTHORIZED,
    AppError,
)

ENVELOPE_KEYS = {"code", "message", "data", "trace_id"}


class FakeRuntime:
    """最小 runtime fake：只实现壳 API 会调用的方法，状态与调用记录可断言。"""

    def __init__(self, tmp_path: Path):
        self.revision = 1
        self.profile = "standard"
        self.is_safe_mode = False
        self.services: dict = {}
        self.capabilities = CapabilityRegistry()
        self.settings_hub = SettingsHub(
            tmp_path / "plugin-data",
            Credentials(tmp_path / "credentials.json"),
        )
        self.plugins_dir = tmp_path / "plugins"
        self.available: list[dict] = []
        self.calls: list[tuple[str, dict]] = []
        self.plugins: dict[str, dict] = {
            "apphub-demo": {
                "id": "apphub-demo",
                "name": "演示插件",
                "version": "1.0.0",
                "apiVersion": "1",
                "status": "active",
                "enabled": True,
                "activation": "startup",
                "origin": "manual",
                "pinned": False,
                "consent_digest": None,
                "consent": None,
                "error": None,
                "diagnostics": [],
                "permissions": [],
                "permission_labels": {},
                "webBaseUrl": "",
                "entryUrl": "",
                "webCssUrl": "",
                "contributes": {
                    "nav": [],
                    "routes": [],
                    "settingsTabs": [],
                    "slots": [],
                    "capabilities": [],
                },
            }
        }
        self.payload = {
            "revision": self.revision,
            "plugins": list(self.plugins.values()),
            "diagnostics": [],
            "route_overrides": {},
            "preferred_providers": {},
            "root_claimed": False,
            "profile": self.profile,
            "safe_mode": False,
        }

    def _record(self, name: str, **data) -> None:
        self.calls.append((name, data))

    def _bump(self) -> None:
        self.revision += 1
        self.payload["revision"] = self.revision

    def of(self, name: str) -> list[dict]:
        return [data for call_name, data in self.calls if call_name == name]

    # ---------------------------------------------------------- 壳 API 会用到的方法
    def list_plugins_payload(self) -> dict:
        payload = copy.deepcopy(self.payload)
        payload["revision"] = self.revision
        payload["plugins"] = copy.deepcopy(list(self.plugins.values()))
        return payload

    def available_packages(self) -> list[dict]:
        return copy.deepcopy(self.available)

    def install_package(
        self,
        *,
        zip_path=None,
        dir_path=None,
        enable: bool = True,
        auto_enable: bool = True,
        origin: str = "manual",
    ) -> dict:
        record = {
            "zip_path": str(zip_path) if zip_path is not None else None,
            "dir_path": str(dir_path) if dir_path is not None else None,
            "enable": enable,
        }
        if zip_path is not None:
            path = Path(zip_path)
            record["zip_bytes"] = path.read_bytes()
        self._record("install_package", **record)
        self._bump()
        return {"pluginId": "apphub-demo", "enable": enable, "via": "zip" if zip_path else "dir"}

    def enable(self, plugin_id: str) -> dict:
        self._record("enable", plugin_id=plugin_id)
        self.plugins[plugin_id]["enabled"] = True
        self.plugins[plugin_id]["status"] = "active"
        self._bump()
        return copy.deepcopy(self.plugins[plugin_id])

    def disable(self, plugin_id: str) -> dict:
        self._record("disable", plugin_id=plugin_id)
        self.plugins[plugin_id]["enabled"] = False
        self.plugins[plugin_id]["status"] = "disabled"
        self._bump()
        return copy.deepcopy(self.plugins[plugin_id])

    def reload(self, plugin_id: str) -> dict:
        self._record("reload", plugin_id=plugin_id)
        self._bump()
        return {"id": plugin_id, "reloaded": True}

    def ensure_active(self, plugin_id: str) -> dict:
        self._record("ensure_active", plugin_id=plugin_id)
        return {"id": plugin_id, "status": "active"}

    def set_consent(self, plugin_id: str, digest: str, confirm: bool) -> dict:
        self._record("set_consent", plugin_id=plugin_id, digest=digest, confirm=confirm)
        self._bump()
        return {"id": plugin_id, "consent_digest": digest if confirm else None, "confirm": confirm}

    def set_state_plugin_fields(self, plugin_id: str, **fields) -> dict:
        self._record("set_state_plugin_fields", plugin_id=plugin_id, fields=dict(fields))
        self.plugins[plugin_id].update(fields)
        self._bump()
        return copy.deepcopy(self.plugins[plugin_id])

    def set_preferred_providers(self, mapping: dict) -> dict:
        self._record("set_preferred_providers", mapping=dict(mapping))
        self.payload["preferred_providers"] = dict(mapping)
        self._bump()
        return dict(mapping)

    def set_route_overrides(self, mapping: dict) -> dict:
        self._record("set_route_overrides", mapping=dict(mapping))
        self.payload["route_overrides"] = dict(mapping)
        self._bump()
        return dict(mapping)

    def uninstall(self, plugin_id: str, *, purge_data: bool = False) -> dict:
        self._record("uninstall", plugin_id=plugin_id, purge_data=purge_data)
        self.plugins.pop(plugin_id, None)
        self._bump()
        return {"id": plugin_id, "uninstalled": True, "purged": purge_data}

    def get_plugin(self, plugin_id: str) -> dict:
        if plugin_id not in self.plugins:
            raise AppError(CODE_PLUGIN_NOT_FOUND, f"插件不存在：{plugin_id}", field="plugin_id")
        return copy.deepcopy(self.plugins[plugin_id])

    def plugin_state(self, plugin_id: str) -> str:
        return str(self.plugins.get(plugin_id, {}).get("status") or "")


def make_client(tmp_path: Path, *, token: str = ""):
    runtime = FakeRuntime(tmp_path)
    store = ConsoleSettingsStore(tmp_path / "console-settings.json")
    if token:
        store.update({"token": token})
    app = create_shell_app(console_settings=store, runtime=runtime)
    return TestClient(app, follow_redirects=False), runtime, store


def test_list_plugins_and_available_packages(tmp_path):
    client, runtime, _ = make_client(tmp_path)

    listed = client.get("/api/plugins")
    assert listed.status_code == 200
    body = listed.json()
    assert set(body) == ENVELOPE_KEYS
    assert body["code"] == 0
    assert body["data"]["revision"] == 1
    assert [item["id"] for item in body["data"]["plugins"]] == ["apphub-demo"]

    runtime.available = [
        {"id": "apphub-notes", "version": "1.0.0", "dir_path": str(tmp_path / "notes@1.0.0")}
    ]
    available = client.get("/api/plugins/available")
    assert available.status_code == 200
    assert available.json()["code"] == 0
    assert available.json()["data"] == runtime.available


def test_auth_guard_returns_6013_and_supports_both_headers_and_query_token(tmp_path):
    client, _runtime, _store = make_client(tmp_path, token="secret123")

    # 公开端点无需令牌
    status_resp = client.get("/api/auth/status")
    assert status_resp.status_code == 200
    assert status_resp.json()["code"] == 0
    assert status_resp.json()["data"] == {"required": True}

    # 业务端无令牌 / 错令牌均 6013，HTTP 仍 200 且 envelope 四字段完整
    for headers in ({}, {"X-AppHub-Token": "wrong"}):
        resp = client.get("/api/plugins", headers=headers)
        assert resp.status_code == 200
        body = resp.json()
        assert set(body) == ENVELOPE_KEYS
        assert body["code"] == CODE_UNAUTHORIZED
        assert body["data"] == {"token_required": True}

    # 新头、旧头、查询参数三种正确用法
    assert client.get("/api/plugins", headers={"X-AppHub-Token": "secret123"}).json()["code"] == 0
    assert client.get("/api/plugins", headers={"X-DeployHub-Token": "secret123"}).json()["code"] == 0
    assert client.get("/api/plugins", params={"token": "secret123"}).json()["code"] == 0
    # 两套头一致放行，冲突拒绝
    both_same = {"X-AppHub-Token": "secret123", "X-DeployHub-Token": "secret123"}
    both_diff = {"X-AppHub-Token": "secret123", "X-DeployHub-Token": "other123"}
    assert client.get("/api/plugins", headers=both_same).json()["code"] == 0
    assert client.get("/api/plugins", headers=both_diff).json()["code"] == CODE_UNAUTHORIZED

    # 登录接口：错令牌 6013，对令牌 ok
    assert client.post("/api/auth/login", json={"token": "bad"}).json()["code"] == CODE_UNAUTHORIZED
    ok = client.post("/api/auth/login", json={"token": "secret123"}).json()
    assert ok["code"] == 0 and ok["data"] == {"required": True, "ok": True}


def test_plugin_lifecycle_and_consent_endpoints(tmp_path):
    client, runtime, _ = make_client(tmp_path)

    assert client.post("/api/plugins/apphub-demo/enable").json()["code"] == 0
    assert client.post("/api/plugins/apphub-demo/disable").json()["code"] == 0
    assert client.post("/api/plugins/apphub-demo/reload").json()["code"] == 0
    assert client.post("/api/plugins/apphub-demo/ensure-active").json()["code"] == 0
    assert [item["plugin_id"] for item in runtime.of("enable")] == ["apphub-demo"]
    assert [item["plugin_id"] for item in runtime.of("disable")] == ["apphub-demo"]
    assert [item["plugin_id"] for item in runtime.of("reload")] == ["apphub-demo"]
    assert [item["plugin_id"] for item in runtime.of("ensure_active")] == ["apphub-demo"]

    consented = client.post(
        "/api/plugins/apphub-demo/consent",
        json={"digest": "abc123", "confirm": True},
    )
    assert consented.status_code == 200
    assert consented.json()["code"] == 0
    assert runtime.of("set_consent") == [
        {"plugin_id": "apphub-demo", "digest": "abc123", "confirm": True}
    ]

    # 缺 digest 由 pydantic 转 6010 envelope
    missing = client.post("/api/plugins/apphub-demo/consent", json={"confirm": True})
    assert missing.status_code == 200
    assert missing.json()["code"] == CODE_BAD_REQUEST


def test_patch_plugin_updates_pinned_providers_and_route_overrides(tmp_path):
    client, runtime, _ = make_client(tmp_path)

    pinned = client.patch("/api/plugins/apphub-demo", json={"pinned": True})
    assert pinned.status_code == 200
    body = pinned.json()
    assert body["code"] == 0
    assert body["data"]["plugins"][0]["pinned"] is True
    assert runtime.of("set_state_plugin_fields") == [
        {"plugin_id": "apphub-demo", "fields": {"pinned": True}}
    ]

    combined = client.patch(
        "/api/plugins/apphub-demo",
        json={
            "preferred_providers": {"apphub.event-log": "apphub-demo"},
            "route_overrides": {"/events": "apphub-demo"},
        },
    )
    assert combined.status_code == 200
    assert combined.json()["code"] == 0
    assert runtime.of("set_preferred_providers") == [
        {"mapping": {"apphub.event-log": "apphub-demo"}}
    ]
    assert runtime.of("set_route_overrides") == [{"mapping": {"/events": "apphub-demo"}}]
    assert combined.json()["data"]["preferred_providers"] == {"apphub.event-log": "apphub-demo"}
    assert combined.json()["data"]["route_overrides"] == {"/events": "apphub-demo"}


def test_capabilities_invoke_requires_confirm_for_dangerous(tmp_path):
    client, runtime, _ = make_client(tmp_path)
    executed: list[dict] = []

    def restart(args: dict) -> dict:
        executed.append(dict(args))
        return {"restarted": args.get("service_id", "")}

    runtime.capabilities.register(
        "apphub-demo",
        {"object": "svc", "action": "restart", "title": "重启服务", "dangerous": True},
        restart,
    )
    runtime.capabilities.register(
        "apphub-demo",
        {"object": "svc", "action": "list", "title": "服务列表", "dangerous": False},
        lambda _args: {"items": []},
    )

    dangerous_fqn = "apphub:apphub-demo:svc.restart"
    for payload in (
        {"fqn": dangerous_fqn, "args": {"service_id": "s1"}},
        {"fqn": dangerous_fqn, "args": {"service_id": "s1"}, "confirm": False},
    ):
        resp = client.post("/api/capabilities/invoke", json=payload)
        assert resp.status_code == 200
        assert resp.json()["code"] == CODE_BAD_REQUEST
        assert "confirm" in resp.json()["message"]
    assert executed == []

    confirmed = client.post(
        "/api/capabilities/invoke",
        json={"fqn": dangerous_fqn, "args": {"service_id": "s1"}, "confirm": True},
    )
    assert confirmed.status_code == 200
    assert confirmed.json()["code"] == 0
    assert confirmed.json()["data"] == {"restarted": "s1"}
    assert executed == [{"service_id": "s1"}]

    # 非危险能力不要求 confirm；args 缺省按 {} 传
    safe = client.post(
        "/api/capabilities/invoke",
        json={"fqn": "apphub:apphub-demo:svc.list"},
    )
    assert safe.json()["code"] == 0
    assert safe.json()["data"] == {"items": []}

    missing = client.post(
        "/api/capabilities/invoke",
        json={"fqn": "apphub:apphub-demo:svc.unknown"},
    )
    assert missing.json()["code"] == CODE_PLUGIN_NOT_ENABLED


def test_plugin_settings_get_put_fingerprint_and_unknown(tmp_path):
    client, runtime, _ = make_client(tmp_path)
    runtime.settings_hub.register_schema(
        "apphub-demo",
        {
            "poll_s": {"type": "integer", "default": 5, "min": 1, "max": 60},
            "note": {"type": "string", "default": ""},
        },
    )

    snapshot_resp = client.get("/api/plugins/apphub-demo/settings")
    assert snapshot_resp.status_code == 200
    snapshot = snapshot_resp.json()
    assert snapshot["code"] == 0
    assert snapshot["data"]["pluginId"] == "apphub-demo"
    assert snapshot["data"]["values"]["poll_s"] == 5
    assert isinstance(snapshot["data"]["fingerprint"], str)

    saved = client.put(
        "/api/plugins/apphub-demo/settings",
        json={"patch": {"poll_s": 12}, "fingerprint": snapshot["data"]["fingerprint"]},
    )
    assert saved.status_code == 200
    assert saved.json()["code"] == 0
    assert saved.json()["data"]["values"]["poll_s"] == 12
    assert saved.json()["data"]["revision"] == 1

    # 用旧指纹保存 -> 6035（外部修改保护）
    stale = client.put(
        "/api/plugins/apphub-demo/settings",
        json={"patch": {"poll_s": 20}, "fingerprint": snapshot["data"]["fingerprint"]},
    )
    assert stale.json()["code"] == CODE_PLUGIN_CONFIG_CONFLICT

    # 类型不合法 -> 6010
    bad = client.put(
        "/api/plugins/apphub-demo/settings",
        json={"patch": {"poll_s": "not-a-number"}, "fingerprint": saved.json()["data"]["fingerprint"]},
    )
    assert bad.json()["code"] == CODE_BAD_REQUEST

    unknown = client.get("/api/plugins/no-such-plugin/settings")
    assert unknown.json()["code"] == CODE_PLUGIN_NOT_FOUND


def test_install_from_dir_path_and_package_id(tmp_path):
    client, runtime, _ = make_client(tmp_path)
    source_dir = tmp_path / "src-plugin"
    source_dir.mkdir()

    by_dir = client.post(
        "/api/plugins/install",
        params={"enable": "false"},
        json={"dir_path": str(source_dir)},
    )
    assert by_dir.status_code == 200
    assert by_dir.json()["code"] == 0
    call = runtime.of("install_package")[-1]
    assert call["dir_path"] == str(source_dir)
    assert call["zip_path"] is None
    assert call["enable"] is False

    packaged_dir = tmp_path / "packages" / "apphub-notes@1.2.3"
    runtime.available = [
        {"id": "apphub-notes", "version": "1.2.3", "dir_path": str(packaged_dir)}
    ]
    by_id = client.post("/api/plugins/install", json={"package_id": "apphub-notes"})
    assert by_id.status_code == 200
    assert by_id.json()["code"] == 0
    call = runtime.of("install_package")[-1]
    assert call["dir_path"] == str(packaged_dir)
    assert call["enable"] is True

    # package_id 也可指向 zip 条目
    zip_file = tmp_path / "packages" / "demo-1.0.0.zip"
    runtime.available.append({"id": "demo-zip", "zip_path": str(zip_file)})
    # 只验证参数解析：创建该 zip，让 fake 读字节不报错
    zip_file.parent.mkdir(parents=True, exist_ok=True)
    zip_file.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
    by_zip_id = client.post("/api/plugins/install", json={"package_id": "demo-zip"})
    assert by_zip_id.status_code == 200
    assert runtime.of("install_package")[-1]["zip_path"] == str(zip_file)

    missing_fields = client.post("/api/plugins/install", json={})
    assert missing_fields.json()["code"] == CODE_BAD_REQUEST

    unknown_pkg = client.post("/api/plugins/install", json={"package_id": "no-such-pkg"})
    assert unknown_pkg.json()["code"] == CODE_PLUGIN_NOT_FOUND

    bad_json = client.post(
        "/api/plugins/install",
        content=b"{not-json",
        headers={"Content-Type": "application/json"},
    )
    assert bad_json.json()["code"] == CODE_BAD_REQUEST


def test_install_raw_octet_stream_writes_temp_file_and_cleans_up(tmp_path):
    client, runtime, _ = make_client(tmp_path)
    payload = b"PK\x03\x04fake-zip-bytes-for-upload"

    resp = client.post(
        "/api/plugins/install",
        params={"enable": "true"},
        content=payload,
        headers={
            "Content-Type": "application/octet-stream",
            "X-Filename": "demo%20plugin.zip",
        },
    )
    assert resp.status_code == 200
    assert resp.json()["code"] == 0
    call = runtime.of("install_package")[-1]
    assert call["zip_path"] is not None
    assert call["zip_bytes"] == payload
    assert call["enable"] is True
    # 临时文件在 install_package 返回后必须被清理
    assert not Path(call["zip_path"]).exists()

    empty = client.post(
        "/api/plugins/install",
        content=b"",
        headers={"Content-Type": "application/octet-stream"},
    )
    assert empty.json()["code"] == CODE_BAD_REQUEST


def test_delete_plugin_requires_confirm_and_purge_flag(tmp_path):
    client, runtime, _ = make_client(tmp_path)

    refused = client.delete("/api/plugins/apphub-demo")
    assert refused.status_code == 200
    assert refused.json()["code"] == CODE_BAD_REQUEST
    assert runtime.of("uninstall") == []

    removed = client.delete(
        "/api/plugins/apphub-demo",
        params={"confirm": "true", "purge_data": "true"},
    )
    assert removed.status_code == 200
    assert removed.json()["code"] == 0
    assert runtime.of("uninstall") == [{"plugin_id": "apphub-demo", "purge_data": True}]
    listed = client.get("/api/plugins").json()["data"]["plugins"]
    assert all(item["id"] != "apphub-demo" for item in listed)


def test_http_confirm_fields_are_strict_booleans(tmp_path):
    """`confirm` 只认 JSON true/false：字符串 "true"、数字 1、"yes" 等宽松真值一律 6010。"""
    client, runtime, _ = make_client(tmp_path)
    executed: list[dict] = []
    runtime.capabilities.register(
        "apphub-demo",
        {"object": "svc", "action": "danger", "title": "危险", "dangerous": True},
        lambda args: executed.append(dict(args)) or {"ok": True},
    )
    for bad in ("true", 1, "yes", "on", 1.0):
        cap = client.post(
            "/api/capabilities/invoke",
            json={"fqn": "apphub:apphub-demo:svc.danger", "confirm": bad},
        )
        assert cap.status_code == 200
        assert cap.json()["code"] == CODE_BAD_REQUEST, (bad, cap.json())
        consent = client.post(
            "/api/plugins/apphub-demo/consent",
            json={"digest": "abc123", "confirm": bad},
        )
        assert consent.status_code == 200
        assert consent.json()["code"] == CODE_BAD_REQUEST, (bad, consent.json())
    assert executed == []
    assert runtime.of("set_consent") == []

    ok = client.post(
        "/api/capabilities/invoke",
        json={"fqn": "apphub:apphub-demo:svc.danger", "confirm": True},
    )
    assert ok.json()["code"] == 0
    ok_consent = client.post(
        "/api/plugins/apphub-demo/consent",
        json={"digest": "abc123", "confirm": True},
    )
    assert ok_consent.json()["code"] == 0
