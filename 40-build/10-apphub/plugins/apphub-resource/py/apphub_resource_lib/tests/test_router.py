"""资源监控插件 HTTP router 单测：FastAPI + TestClient 直接挂 `/api/resource`。

不经过壳、不起真实网络：上报请求用 `urllib.request.urlopen` 打桩。
"""

import json
from unittest.mock import patch

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException as StarletteHTTPException

from apphub.plugin_sdk import AppError, ResourceReportConfig, envelope
from apphub_resource_lib.http import build_router
from apphub_resource_lib.telemetry.reporter import ResourceReporter
from apphub_resource_lib.telemetry.settings import ResourceSettings


class FakeResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _make_client(tmp_path):
    settings = ResourceSettings(tmp_path / "resource-report.json", ResourceReportConfig())
    reporter = ResourceReporter(
        settings=settings,
        probe=lambda: {
            "cpu": {"cores": 8, "usage_percent": 12.5},
            "mem": {"total_mb": 16000, "avail_mb": 9000, "used_percent": 44},
            "disk": {"total_gb": 512, "used_gb": 200, "used_percent": 39},
            "gpu": None,
            "net": {
                "iface": "eth0",
                "ip": "192.0.2.2",
                "rx_mbps": 1.5,
                "tx_mbps": 0.5,
            },
        },
        extensions=lambda: [],
    )
    app = FastAPI()

    @app.exception_handler(AppError)
    async def _on_app_error(_: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(envelope(exc.code, exc.message))

    @app.exception_handler(StarletteHTTPException)
    async def _on_http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = 6001 if exc.status_code == 404 else 6010
        return JSONResponse(envelope(code, f"HTTP {exc.status_code}：{exc.detail}"))

    app.include_router(build_router(settings, reporter), prefix="/api/resource")
    return TestClient(app), settings, reporter


def test_router_exposes_exactly_three_routes(tmp_path):
    settings, reporter = _make_client(tmp_path)[1:]
    router = build_router(settings, reporter)
    actual = set()
    for route in router.routes:
        for method in getattr(route, "methods", ()) or ():
            if method == "HEAD":  # Starlette 给 GET 自动派生 HEAD，不算显式路由
                continue
            actual.add((method, route.path))

    assert actual == {
        ("GET", "/"),
        ("PUT", "/config"),
        ("POST", "/report"),
    }


def test_get_resource_returns_config_payload_and_report(tmp_path):
    client, _settings, _reporter = _make_client(tmp_path)

    body = client.get("/api/resource/").json()

    assert body["code"] == 0, body
    data = body["data"]
    assert set(data) == {"config", "payload", "report"}
    assert data["config"]["enabled"] is False
    assert data["config"]["token_set"] is False
    assert "token" not in data["config"]  # 明文永不出后端
    assert data["payload"]["cpu"] == {"cores": 8, "usage_percent": 12.5}
    # 没有服务摘要 provider 时，仍按 include_services=true 附上网络扩展
    assert [item["key"] for item in data["payload"]["extensions"]] == [
        "net_ip",
        "net_iface",
        "net_rate",
    ]
    assert data["report"]["running"] is False


def test_put_config_only_changes_given_fields_and_never_returns_token(tmp_path):
    client, _settings, _reporter = _make_client(tmp_path)

    first = client.put(
        "/api/resource/config",
        json={
            "enabled": True,
            "url": "http://127.0.0.1:8008/api/resources/heartbeat",
            "token": "s3cret",
            "node_id": "node-a",
            "role": "部署中枢",
            "interval_s": 20,
            "include_services": False,
        },
    ).json()
    assert first["code"] == 0, first
    assert "token" not in first["data"]["config"]
    assert first["data"]["config"]["token_set"] is True

    # 只给 node_id：其余字段保持原值
    second = client.put("/api/resource/config", json={"node_id": "node-b"}).json()
    assert second["code"] == 0
    config = second["data"]["config"]
    assert config["node_id"] == "node-b"
    assert config["enabled"] is True
    assert config["url"] == "http://127.0.0.1:8008/api/resources/heartbeat"
    assert config["role"] == "部署中枢"
    assert config["interval_s"] == 20
    assert config["include_services"] is False
    assert config["token_set"] is True

    # 空 patch：什么都不动
    third = client.put("/api/resource/config", json={}).json()
    assert third["code"] == 0
    assert third["data"]["config"] == config


def test_put_token_omitted_keeps_it_and_explicit_empty_clears(tmp_path):
    client, _settings, _reporter = _make_client(tmp_path)

    client.put("/api/resource/config", json={"token": "s3cret"})
    kept = client.put("/api/resource/config", json={"role": "新角色"}).json()
    # 没给 token（None）＝ 不改；回包只回 token_set
    assert kept["data"]["config"]["token_set"] is True
    assert "token" not in kept["data"]["config"]

    cleared = client.put("/api/resource/config", json={"token": ""}).json()
    assert cleared["data"]["config"]["token_set"] is False


def test_put_invalid_config_returns_6010_and_keeps_old(tmp_path):
    client, settings, _reporter = _make_client(tmp_path)

    bad = client.put("/api/resource/config", json={"interval_s": 0.2}).json()

    assert bad["code"] == 6010
    assert "上报周期" in bad["message"]
    assert settings.get().interval_s == ResourceReportConfig().interval_s


def test_payload_omits_extensions_when_include_services_false(tmp_path):
    client, _settings, _reporter = _make_client(tmp_path)

    client.put("/api/resource/config", json={"include_services": False})
    data = client.get("/api/resource/").json()["data"]

    assert "extensions" not in data["payload"]


def test_post_report_without_token_returns_6010(tmp_path):
    client, _settings, _reporter = _make_client(tmp_path)

    body = client.post("/api/resource/report").json()

    assert body["code"] == 6010
    assert "令牌" in body["message"]


def test_post_report_success_returns_result(tmp_path):
    client, _settings, reporter = _make_client(tmp_path)
    client.put(
        "/api/resource/config",
        json={
            "enabled": False,
            "url": "http://127.0.0.1:8008/api/resources/heartbeat",
            "token": "t0ken",
            "node_id": "znode",
            "role": "部署中枢",
        },
    )
    upstream = json.dumps({"code": 0, "data": {"accepted": True}}).encode()

    with patch("urllib.request.urlopen", return_value=FakeResponse(upstream)):
        body = client.post("/api/resource/report").json()

    assert body["code"] == 0, body
    assert body["data"]["ok"] is True
    assert body["data"]["node_id"] == "znode"
    assert body["data"]["role"] == "部署中枢"
    assert body["data"]["data"] == {"accepted": True}
    assert reporter.state()["ok"] == 1


def test_post_report_failure_returns_6010_with_backend_message(tmp_path):
    client, _settings, reporter = _make_client(tmp_path)
    client.put(
        "/api/resource/config",
        json={
            "url": "http://127.0.0.1:8008/api/resources/heartbeat",
            "token": "t0ken",
        },
    )

    with patch("urllib.request.urlopen", side_effect=OSError("拒绝连接")):
        body = client.post("/api/resource/report").json()

    assert body["code"] == 6010
    assert "拒绝连接" in body["message"]
    assert reporter.state()["fail"] == 1
