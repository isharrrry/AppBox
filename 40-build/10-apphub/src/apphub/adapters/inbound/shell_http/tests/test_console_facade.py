"""壳普通门面测试（计划 Task 2.4）：

- `/api/health` 的 `plugins_revision` 与 watchdog 外形；
- `/api/console/settings` 聚合门面与回落 `ConsoleSettingsStore` 的 restart_required；
- `/api/events` 无 provider 回 6025、有 provider 时参数转发与 limit 夹取。
"""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from apphub.adapters.inbound.shell_http import create_shell_app
from apphub.adapters.outbound.console_settings import ConsoleSettingsStore
from apphub.application.shared.errors import (
    CODE_BAD_REQUEST,
    CODE_NOT_FOUND,
    CODE_PLUGIN_NOT_ENABLED,
)
from apphub.plugin_sdk.ports import (
    SERVICE_EVENT_LOG,
    SERVICE_SERVICE_CONTROL,
)


class FakeServices:
    def __init__(self) -> None:
        self.items: dict = {}

    def get(self, name: str, default=None):
        return self.items.get(name, default)


class FakeRuntime:
    def __init__(self, *, revision: int = 42, profile: str = "ops", safe_mode: bool = False):
        self.revision = revision
        self.profile = profile
        self.is_safe_mode = safe_mode
        self.services = FakeServices()


class ControlHealth:
    def __init__(self, payload: dict):
        self.payload = payload

    def health(self) -> dict:
        return dict(self.payload)


class EventProvider:
    def __init__(self, events: list[dict]):
        self.events = list(events)
        self.calls: list[dict] = []

    def query(self, **kwargs):
        self.calls.append(dict(kwargs))
        return list(self.events)


class FakeFacade:
    """模拟组合根的 ConsoleFacade：聚合壳 3 键 + 插件 legacy 字段。"""

    def __init__(self, data: dict, *, emit_restart_flag: bool = True):
        self.data = dict(data)
        self.applied: list[dict] = []
        self.emit_restart_flag = emit_restart_flag

    def aggregate(self) -> dict:
        return dict(self.data)

    def apply(self, patch: dict) -> dict:
        self.applied.append(dict(patch))
        before = (self.data.get("bind_host"), self.data.get("bind_port"))
        self.data.update(patch)
        result = dict(self.data)
        if self.emit_restart_flag:
            result["restart_required"] = before != (self.data.get("bind_host"), self.data.get("bind_port"))
        return result


def make_client(
    tmp_path: Path,
    *,
    runtime: FakeRuntime | None = None,
    console_facade=None,
    image_file_bytes=None,
):
    runtime = runtime or FakeRuntime()
    store = ConsoleSettingsStore(tmp_path / "console-settings.json")
    app = create_shell_app(
        console_settings=store,
        runtime=runtime,
        console_facade=console_facade,
        image_file_bytes=image_file_bytes,
    )
    return TestClient(app, follow_redirects=False), runtime, store


def test_health_reports_plugins_revision_and_watchdog_shape(tmp_path):
    runtime = FakeRuntime(revision=42, profile="ops", safe_mode=False)
    runtime.services.items[SERVICE_SERVICE_CONTROL] = ControlHealth({"running": True, "interval_s": 5})
    client, _, _ = make_client(tmp_path, runtime=runtime)

    resp = client.get("/api/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == 0
    data = body["data"]
    assert data["status"] == "ok"
    assert isinstance(data["uptime_s"], (int, float))
    assert data["watchdog"] == {"running": True, "interval_s": 5}
    assert isinstance(data["server_time"], str) and "T" in data["server_time"]
    assert data["plugins_revision"] == 42
    assert data["profile"] == "ops"
    assert data["safe_mode"] is False


def test_health_without_service_control_uses_neutral_watchdog(tmp_path):
    client, _, _ = make_client(tmp_path, runtime=FakeRuntime(revision=7, profile="bare"))

    data = client.get("/api/health").json()["data"]
    assert data["watchdog"] == {"running": False, "interval_s": 0}
    assert data["plugins_revision"] == 7
    assert data["profile"] == "bare"


def test_console_settings_fallback_aggregate_and_restart_required(tmp_path):
    client, _, _ = make_client(tmp_path)

    initial = client.get("/api/console/settings")
    assert initial.status_code == 200
    body = initial.json()
    assert body["code"] == 0
    data = body["data"]
    assert data["bind_host"] == "127.0.0.1"
    assert data["bind_port"] == 5100
    assert data["token_set"] is False
    # 插件化后壳自己的 console-settings 只暴露宿主三键；品牌/服务字段由已启用插件的 section 提供
    # （无 facade 的回落模式下不出现 app_title）。
    assert "app_title" not in data

    # 改监听端口 -> restart_required=True
    port_saved = client.put("/api/console/settings", json={"bind_port": 5200}).json()
    assert port_saved["code"] == 0
    assert port_saved["data"]["bind_port"] == 5200
    assert port_saved["data"]["restart_required"] is True

    # 改令牌 -> restart_required=False，且立即回显 token_set/token_hint（不回明文）
    token_saved = client.put("/api/console/settings", json={"token": "secret123"}).json()
    assert token_saved["code"] == 0
    assert token_saved["data"]["token_set"] is True
    assert token_saved["data"]["restart_required"] is False
    assert "secret123" not in str(token_saved["data"])
    authed = client.get("/api/console/settings", headers={"X-AppHub-Token": "secret123"})
    assert authed.json()["data"]["token_set"] is True

    # 非法配置走 envelope 6010（不是 422）
    invalid = client.put(
        "/api/console/settings",
        json={"bind_port": 70000},
        headers={"X-AppHub-Token": "secret123"},
    )
    assert invalid.status_code == 200
    assert invalid.json()["code"] == CODE_BAD_REQUEST


def test_console_facade_aggregate_apply_and_extra_plugin_fields(tmp_path):
    facade = FakeFacade(
        {
            "token_set": False,
            "token_hint": "",
            "bind_host": "127.0.0.1",
            "bind_port": 5100,
            "app_title": "聚合标题",
            "app_subtitle": "apphub",
            "legacy_plugin_section": {"tick_interval_s": 3},
        }
    )
    client, _, _ = make_client(tmp_path, console_facade=facade)

    aggregated = client.get("/api/console/settings").json()
    assert aggregated["code"] == 0
    assert aggregated["data"]["app_title"] == "聚合标题"
    assert aggregated["data"]["legacy_plugin_section"] == {"tick_interval_s": 3}

    patch = {"bind_port": 5201, "legacy_plugin_section": {"tick_interval_s": 5}}
    saved = client.put("/api/console/settings", json=patch).json()
    assert saved["code"] == 0
    assert facade.applied == [patch]
    assert saved["data"]["bind_port"] == 5201
    assert saved["data"]["legacy_plugin_section"] == {"tick_interval_s": 5}
    assert saved["data"]["restart_required"] is True

    # 只改插件 legacy 字段 -> 无需重启
    legacy_only = client.put(
        "/api/console/settings",
        json={"app_title": "再改一次"},
    ).json()
    assert legacy_only["code"] == 0
    assert legacy_only["data"]["restart_required"] is False


def test_console_facade_without_restart_flag_gets_shell_computed_flag(tmp_path):
    facade = FakeFacade(
        {"bind_host": "127.0.0.1", "bind_port": 5100, "app_title": "x"},
        emit_restart_flag=False,
    )
    client, _, _ = make_client(tmp_path, console_facade=facade)

    saved = client.put("/api/console/settings", json={"bind_host": "localhost"}).json()
    assert saved["code"] == 0
    assert saved["data"]["restart_required"] is True

    saved_again = client.put("/api/console/settings", json={"app_title": "y"}).json()
    assert saved_again["data"]["restart_required"] is False


def test_events_without_provider_returns_6025(tmp_path):
    client, _, _ = make_client(tmp_path)
    resp = client.get("/api/events")
    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == CODE_PLUGIN_NOT_ENABLED
    assert body["message"] == "事件日志插件未安装或未启用"
    assert body["data"] is None


def test_events_provider_query_arguments_and_limit_clamp(tmp_path):
    events = [{"kind": "state", "text": "s1 started", "level": "info"}]
    provider = EventProvider(events)
    runtime = FakeRuntime()
    runtime.services.items[SERVICE_EVENT_LOG] = provider
    client, _, _ = make_client(tmp_path, runtime=runtime)

    resp = client.get(
        "/api/events",
        params={
            "service_id": "s1",
            "source": "supervisor",
            "kind": "state",
            "level": "error",
            "q": "中文搜索",
            "limit": 500,
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == 0
    assert body["data"] == {"events": events}
    assert provider.calls[-1] == {
        "service_id": "s1",
        "source": "supervisor",
        "kind": "state",
        "level": "error",
        "q": "中文搜索",
        "limit": 300,
    }

    # 省略参数：默认 limit=80，其余为空串
    client.get("/api/events")
    assert provider.calls[-1] == {
        "service_id": "",
        "source": "",
        "kind": "",
        "level": "",
        "q": "",
        "limit": 80,
    }

    # 下限夹到 1
    client.get("/api/events", params={"limit": -5})
    assert provider.calls[-1]["limit"] == 1


def test_icon_endpoint_reads_image_with_nosniff_and_svg_csp(tmp_path):
    png = b"\x89PNG\r\n\x1a\n" + b"icon"
    svg = b"<svg xmlns='http://www.w3.org/2000/svg'></svg>"

    def reader(path: str):
        if path.endswith("big.png"):
            return b"x" * (2 * 1024 * 1024 + 1), "image/png"
        if path.endswith(".html"):
            return b"<script>alert(1)</script>", "text/html"
        if path.endswith(".png"):
            return png, "image/png"
        if path.endswith(".svg"):
            return svg, "image/svg+xml"
        return None

    client, _, _ = make_client(tmp_path, image_file_bytes=reader)

    png_resp = client.get("/api/icon", params={"path": "C:/icons/a.png"})
    assert png_resp.status_code == 200
    assert png_resp.content == png
    assert png_resp.headers["content-type"].startswith("image/png")
    assert png_resp.headers["x-content-type-options"] == "nosniff"

    svg_resp = client.get("/api/icon", params={"path": "C:/icons/a.svg"})
    assert svg_resp.status_code == 200
    assert svg_resp.headers["content-type"].startswith("image/svg+xml")
    assert svg_resp.headers["content-security-policy"] == "script-src 'none'; style-src 'unsafe-inline'"

    # 超过 2MB、非图片 MIME、读不到文件 -> 统一 6001（HTTP 200 envelope）
    for bad_path in ("C:/icons/big.png", "C:/icons/a.html", "C:/icons/missing.bin"):
        resp = client.get("/api/icon", params={"path": bad_path})
        assert resp.status_code == 200
        assert resp.json()["code"] == CODE_NOT_FOUND
