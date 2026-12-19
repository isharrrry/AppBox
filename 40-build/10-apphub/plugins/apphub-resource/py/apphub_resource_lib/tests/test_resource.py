"""资源上报：配置校验、payload 结构、落盘、上报线程与 HTTP 契约。

全部用假 HTTP（`urllib.request.urlopen` 打补丁），不产生真实网络请求。
"""

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException as StarletteHTTPException

from apphub.plugin_sdk import AppError, ResourceReportConfig, envelope
from apphub.application.shared.models import (
    STATUS_FAILED,
    STATUS_RUNNING,
    RunState,
)
from apphub_resource_lib.http import build_router
from apphub_resource_lib.telemetry import probe
from apphub_resource_lib.telemetry.reporter import ResourceReporter
from apphub_resource_lib.telemetry.resource import (
    MAX_EXTENSIONS,
    build_payload,
    network_extensions,
    service_extensions,
)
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


def state(**patch) -> RunState:
    base = dict(service_id="mod-x", status=STATUS_RUNNING, watchdog=False, watch_suppressed=False)
    base.update(patch)
    return RunState(**base)


def make_reporter(tmp_path, config, body):
    settings = ResourceSettings(tmp_path / "r.json", config)
    return ResourceReporter(
        settings=settings,
        probe=lambda: {"cpu": {"cores": 2}, "mem": None, "disk": None, "gpu": None, "net": None},
        extensions=lambda: [{"key": "deploy_services", "label": "条目总数", "unit": "个", "value": 1}],
    )


# ---------------------------------------------------------------- 配置


def test_default_config_is_disabled():
    config = ResourceReportConfig()
    assert config.enabled is False
    assert config.interval_s == 10.0
    assert config.include_services is True


@pytest.mark.parametrize(
    "patch_",
    [
        {"url": "ftp://x"},
        {"role": ""},
        {"role": "角" * 33},
        {"interval_s": 0.5},
        {"interval_s": 301},
    ],
)
def test_validate_rejects_bad_values(patch_):
    with pytest.raises(ValueError):
        ResourceReportConfig(**patch_).validate()


def test_node_id_falls_back_to_hostname():
    assert ResourceReportConfig().resolved_node_id()


# ---------------------------------------------------------------- payload


def test_build_payload_shape():
    config = ResourceReportConfig(enabled=True, node_id="znode", role="部署中枢")
    snapshot = {
        "cpu": {"cores": 8},
        "mem": {"total_mb": 1024},
        "disk": None,
        "gpu": None,
        "net": None,
    }

    payload = build_payload(config, snapshot, service_extensions([state()]))

    assert payload["node_id"] == "znode"
    assert payload["role"] == "部署中枢"
    assert payload["mem"] == {"total_mb": 1024}
    assert payload["gpu"] is None
    # 条目摘要合成一条；snapshot 里 net 是 None，所以没有网络项。
    assert [item["key"] for item in payload["extensions"]] == ["deploy_summary"]


def test_build_payload_omits_extensions_when_disabled():
    payload = build_payload(ResourceReportConfig(include_services=False), {}, [{"key": "k", "value": 1}])
    assert "extensions" not in payload


def test_build_payload_truncates_extensions():
    payload = build_payload(
        ResourceReportConfig(), {}, [{"key": f"k{i}", "value": i} for i in range(MAX_EXTENSIONS + 5)]
    )
    assert len(payload["extensions"]) == MAX_EXTENSIONS


def test_service_extensions_counts():
    states = [
        state(status=STATUS_RUNNING),
        state(status=STATUS_FAILED),
        state(status=STATUS_RUNNING, watchdog=True),
        state(status=STATUS_RUNNING, watchdog=True, watch_suppressed=True),
    ]

    rows = service_extensions(states)

    # 一条文本，不铺成四行；被手动停止压住的那条不算值守中。
    assert len(rows) == 1
    assert rows[0]["key"] == "deploy_summary"
    assert rows[0]["value"] == "4 个条目 · 3 运行 · 1 失败 · 1 值守"


def test_network_extensions_reports_ip_iface_and_rate():
    rows = network_extensions(
        {"iface": "eth0", "ip": "192.0.2.10", "rx_mbps": 1.234, "tx_mbps": 0.5}
    )
    by_key = {item["key"]: item["value"] for item in rows}
    assert by_key["net_ip"] == "192.0.2.10"
    assert by_key["net_iface"] == "eth0"
    assert by_key["net_rate"] == "收 1.23 · 发 0.50"


def test_network_extensions_skips_rate_until_second_sample():
    rows = network_extensions({"iface": "eth0", "ip": "192.0.2.2", "rx_mbps": None, "tx_mbps": None})
    keys = [item["key"] for item in rows]
    # 首次采样只有基线：照实不报速率，也不写 0。
    assert "net_rate" not in keys
    assert "net_ip" in keys


def test_network_extensions_is_empty_without_net():
    assert network_extensions(None) == []


def test_build_payload_appends_network_extensions():
    snapshot = {"net": {"iface": "eth0", "ip": "192.0.2.2", "rx_mbps": 2.0, "tx_mbps": 1.0}}
    payload = build_payload(ResourceReportConfig(), snapshot, service_extensions([state()]))
    keys = [item["key"] for item in payload["extensions"]]
    assert keys == ["deploy_summary", "net_ip", "net_iface", "net_rate"]


# ---------------------------------------------------------------- 落盘


def test_settings_persist_and_reload(tmp_path):
    path = tmp_path / "r.json"
    settings = ResourceSettings(path, ResourceReportConfig())

    settings.update({"enabled": True, "node_id": "znode", "token": "t0ken"})
    assert path.is_file()

    reloaded = ResourceSettings(path, ResourceReportConfig())
    assert reloaded.get().enabled is True
    assert reloaded.get().node_id == "znode"
    assert reloaded.get().token == "t0ken"


def test_settings_rejects_invalid_and_keeps_old(tmp_path):
    settings = ResourceSettings(tmp_path / "r.json", ResourceReportConfig())
    with pytest.raises(ValueError):
        settings.update({"interval_s": 0.1})
    assert settings.get().interval_s == 10.0


def test_settings_env_token_wins(tmp_path, monkeypatch):
    monkeypatch.setenv("DEPLOYHUB_RESOURCE_TOKEN", "from-env")
    settings = ResourceSettings(tmp_path / "r.json", ResourceReportConfig(token="from-yaml"))
    assert settings.get().token == "from-env"


def test_settings_env_token_never_persisted(tmp_path, monkeypatch):
    """环境变量令牌只覆盖生效值，首次落盘与后续保存都不得把它抄进文件。"""
    monkeypatch.setenv("APPHUB_RESOURCE_TOKEN", "secret-from-env")
    path = tmp_path / "r.json"
    settings = ResourceSettings(path, ResourceReportConfig(token="from-yaml"))
    assert settings.get().token == "secret-from-env"

    # 首次激活的 update({})：文件里只能是清单默认值，不是 env 令牌。
    settings.update({})
    assert path.is_file()
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["token"] == "from-yaml"
    assert "secret-from-env" not in path.read_text(encoding="utf-8")

    # 界面改其它字段（未提交 token）：仍保留落盘令牌，env 继续优先生效。
    settings.update({"enabled": True, "node_id": "znode"})
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["enabled"] is True
    assert saved["node_id"] == "znode"
    assert saved["token"] == "from-yaml"
    assert "secret-from-env" not in path.read_text(encoding="utf-8")
    assert settings.get().token == "secret-from-env"

    # 用户显式提交 token：落盘的是用户填的值，但 env 优先级仍然更高。
    settings.update({"token": "user-token"})
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["token"] == "user-token"
    assert "secret-from-env" not in path.read_text(encoding="utf-8")
    assert settings.get().token == "secret-from-env"


def test_settings_survives_broken_json(tmp_path):
    path = tmp_path / "r.json"
    path.write_text("{坏掉的 json", encoding="utf-8")
    settings = ResourceSettings(path, ResourceReportConfig(role="部署中枢"))
    assert settings.get().role == "部署中枢"  # 回退清单默认值，不抛


def test_settings_survives_non_object_json(tmp_path):
    path = tmp_path / "r.json"
    path.write_text("[]", encoding="utf-8")
    settings = ResourceSettings(path, ResourceReportConfig(role="部署中枢"))
    assert settings.get().role == "部署中枢"
    assert settings.get().enabled is False


def test_settings_update_with_none_token_keeps_existing(tmp_path):
    path = tmp_path / "r.json"
    settings = ResourceSettings(path, ResourceReportConfig())
    settings.update({"token": "keep-me"})
    settings.update({"token": None})
    assert settings.get().token == "keep-me"
    assert ResourceSettings(path, ResourceReportConfig()).get().token == "keep-me"


# ---------------------------------------------------------------- 上报


def test_reporter_skips_when_disabled(tmp_path):
    reporter = make_reporter(tmp_path, ResourceReportConfig(enabled=False), None)
    result = reporter.report_once()
    assert result["skipped"] is True


def test_reporter_requires_token(tmp_path):
    reporter = make_reporter(tmp_path, ResourceReportConfig(enabled=True, token=""), None)
    result = reporter.report_once()
    assert result["ok"] is False
    assert "令牌" in result["message"]


def test_reporter_success_updates_state(tmp_path):
    body = json.dumps({"code": 0, "data": {"node_id": "znode"}}).encode()
    reporter = make_reporter(
        tmp_path, ResourceReportConfig(enabled=True, node_id="znode", token="t0ken"), body
    )

    with patch("urllib.request.urlopen", return_value=FakeResponse(body)):
        result = reporter.report_once()

    assert result["ok"] is True
    assert result["node_id"] == "znode"
    assert reporter.state()["ok"] == 1
    assert reporter.state()["last_ok"] is True
    assert reporter.state()["consecutive_failures"] == 0


def test_reporter_records_failure(tmp_path):
    reporter = make_reporter(tmp_path, ResourceReportConfig(enabled=True, token="t0ken"), None)

    with patch("urllib.request.urlopen", side_effect=OSError("拒绝连接")):
        result = reporter.report_once()

    assert result["ok"] is False
    assert reporter.state()["fail"] == 1
    assert reporter.state()["consecutive_failures"] == 1
    assert "拒绝连接" in reporter.state()["last_error"]


def test_reporter_rejects_nonzero_code(tmp_path):
    body = json.dumps({"code": 4002, "message": "权限不足"}).encode()
    reporter = make_reporter(tmp_path, ResourceReportConfig(enabled=True, token="bad"), body)

    with patch("urllib.request.urlopen", return_value=FakeResponse(body)):
        result = reporter.report_once()

    assert result["ok"] is False
    assert "4002" in reporter.state()["last_error"]


# ---------------------------------------------------------------- HTTP


@pytest.fixture()
def client(tmp_path):
    """插件 router + FastAPI TestClient（不依赖壳组合根与真实网络）。"""
    settings = ResourceSettings(tmp_path / "r.json", ResourceReportConfig())
    reporter = ResourceReporter(
        settings=settings,
        probe=lambda: {
            "cpu": {"cores": 4},
            "mem": None,
            "disk": None,
            "gpu": None,
            "net": None,
        },
        extensions=lambda: service_extensions([state()]),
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
    return TestClient(app)


def test_api_get_resource_returns_config_and_payload(client):
    data = client.get("/api/resource").json()

    assert data["code"] == 0
    assert data["data"]["config"]["enabled"] is False
    assert data["data"]["config"]["token_set"] is False
    assert data["data"]["payload"]["node_id"]
    assert [item["key"] for item in data["data"]["payload"]["extensions"]] == ["deploy_summary"]
    assert data["data"]["report"]["running"] is False


def test_api_put_config_updates_and_validates(client):
    ok = client.put(
        "/api/resource/config",
        json={"enabled": True, "node_id": "znode", "role": "部署中枢"},
    ).json()
    assert ok["code"] == 0
    assert ok["data"]["config"]["enabled"] is True
    assert ok["data"]["config"]["node_id"] == "znode"

    bad = client.put("/api/resource/config", json={"interval_s": 0.2}).json()
    assert bad["code"] == 6010
    assert "上报周期" in bad["message"]


def test_api_report_without_token_returns_error(client):
    data = client.post("/api/resource/report").json()
    assert data["code"] == 6010
    assert "令牌" in data["message"]


# ------------------------------------------------------- 采集：网络与 GPU
#
# 这两项是「尽力采集」：外部命令 / 系统接口都可能在别的机器上不存在，
# 所以每个失败分支都要验「返回 None」，而不是验「跑在我们的开发机上不报错」。

PROC_NET_DEV = """Inter-|   Receive                                                |  Transmit
 face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed
    lo: 1000000    1000    0    0    0     0          0         0  1000000    1000    0    0    0     0       0          0
  eth0: 5000000    5000    0    0    0     0          0         0  2000000    2000    0    0    0     0       0          0
"""


class FakeCompleted:
    """只要 `returncode` 与 `stdout` 两样：采集代码也只读这两样。"""

    def __init__(self, stdout: str, returncode: int = 0) -> None:
        self.stdout = stdout
        self.returncode = returncode


@pytest.fixture()
def clean_net_cache():
    probe._net_last.clear()
    yield
    probe._net_last.clear()


@pytest.fixture()
def clean_gpu_util():
    """GPU 利用率滚动窗口是模块级状态：每条用例前后清空，避免互相污染。"""
    probe._gpu_util_samples.clear()
    yield
    probe._gpu_util_samples.clear()


def win32(monkeypatch) -> None:
    monkeypatch.setattr(probe.sys, "platform", "win32")


def no_nvml(monkeypatch) -> None:
    """跳过 NVML：装了 NVIDIA 驱动的机器上它真能拿到数据，会让 nvidia-smi 用例失真。"""
    monkeypatch.setattr(probe, "_gpu_nvml", lambda: None)


def test_parse_proc_net_dev_reads_bytes_and_marks_loopback():
    entries = probe._parse_proc_net_dev(PROC_NET_DEV)

    assert [item["iface"] for item in entries] == ["lo", "eth0"]
    assert entries[0]["usable"] is False  # 环回会重复计同一份流量
    assert entries[1] == {"iface": "eth0", "rx": 5000000, "tx": 2000000, "usable": True}


def test_pick_primary_prefers_base_adapter_over_ndis_filter_duplicates():
    """Windows 会把同一块网卡再挂几条筛选器实例，计数器一模一样，不能重复记账。"""
    entries = [
        {"iface": "Loopback Pseudo-Interface 1", "rx": 9_999_999, "tx": 9_999_999, "usable": False},
        {
            "iface": "以太网-WFP Native MAC Layer LightWeight Filter-0000",
            "rx": 3_038_860_800,
            "tx": 12_439_946,
            "usable": True,
        },
        {"iface": "以太网", "rx": 3_038_860_800, "tx": 12_439_946, "usable": True},
    ]

    assert probe._pick_primary(entries)["iface"] == "以太网"


def test_pick_primary_returns_none_without_usable_interface():
    assert probe._pick_primary([]) is None
    assert probe._pick_primary([{"iface": "lo", "rx": 1, "tx": 1, "usable": False}]) is None


def test_net_rate_first_sample_only_records_baseline(clean_net_cache, monkeypatch):
    monkeypatch.setattr(probe, "_now", lambda: 100.0)
    first = probe._net_rate("eth0", 1000, 200)
    assert first == {"rx_mbps": None, "tx_mbps": None, "window_s": 0.0}

    monkeypatch.setattr(probe, "_now", lambda: 102.0)
    second = probe._net_rate("eth0", 1000 + 4_194_304, 200 + 2_097_152)
    assert second["window_s"] == 2.0
    assert second["rx_mbps"] == 2.0  # 4 MiB / 2 s
    assert second["tx_mbps"] == 1.0


def test_net_rate_resets_when_primary_interface_changes(clean_net_cache, monkeypatch):
    monkeypatch.setattr(probe, "_now", lambda: 1.0)
    probe._net_rate("eth0", 100, 100)

    monkeypatch.setattr(probe, "_now", lambda: 2.0)
    switched = probe._net_rate("wlan0", 900, 900)

    assert switched["rx_mbps"] is None  # 换了网卡就没有可比的上一次


def test_net_rate_does_not_report_negative_on_counter_regression(clean_net_cache, monkeypatch):
    monkeypatch.setattr(probe, "_now", lambda: 1.0)
    probe._net_rate("eth0", 10_000, 10_000)

    monkeypatch.setattr(probe, "_now", lambda: 2.0)
    regressed = probe._net_rate("eth0", 5, 5)

    assert regressed["rx_mbps"] is None
    assert regressed["tx_mbps"] is None


def test_net_rate_short_window_reuses_last_rate(clean_net_cache, monkeypatch):
    """0.1 秒后的刷新/另一次轮询：窗口不足 2 秒，沿用上一次速率且不移动基线。"""
    monkeypatch.setattr(probe, "_now", lambda: 10.0)
    probe._net_rate("eth0", 0, 0)
    monkeypatch.setattr(probe, "_now", lambda: 12.0)
    full = probe._net_rate("eth0", 2 * 1048576, 1048576)
    assert full["window_s"] == 2.0

    monkeypatch.setattr(probe, "_now", lambda: 12.1)
    short = probe._net_rate("eth0", 2 * 1048576 + 900_000, 1048576)
    assert short == full

    # 基线仍是 12.0 那次的样本：15.0 时按 3 秒窗口正常重算（rx 3 MiB/3s=1.0，tx 1.5 MiB/3s=0.5）
    monkeypatch.setattr(probe, "_now", lambda: 15.0)
    later = probe._net_rate("eth0", 5 * 1048576, 2_621_440)
    assert later["window_s"] == 3.0
    assert later["rx_mbps"] == 1.0
    assert later["tx_mbps"] == 0.5


def test_net_rate_short_window_without_cached_rate_keeps_baseline(clean_net_cache, monkeypatch):
    """首采后很快又来一次（还没有可沿用速率）：不移动基线、不算 0.1 秒尖峰。"""
    monkeypatch.setattr(probe, "_now", lambda: 10.0)
    probe._net_rate("eth0", 0, 0)
    monkeypatch.setattr(probe, "_now", lambda: 10.1)
    short = probe._net_rate("eth0", 900_000, 0)
    assert short == {"rx_mbps": None, "tx_mbps": None, "window_s": 0.0}

    monkeypatch.setattr(probe, "_now", lambda: 12.0)
    later = probe._net_rate("eth0", 2 * 1048576, 0)
    assert later["window_s"] == 2.0
    assert later["rx_mbps"] == 1.0


def test_net_returns_none_without_any_interface(clean_net_cache, monkeypatch):
    monkeypatch.setattr(probe, "_net_counters", lambda: [])
    assert probe._net() is None


def test_net_reports_primary_interface_and_cumulative_megabytes(clean_net_cache, monkeypatch):
    monkeypatch.setattr(probe, "_net_counters", lambda: probe._parse_proc_net_dev(PROC_NET_DEV))

    net = probe._net()

    assert net["iface"] == "eth0"
    assert net["rx_mbps"] is None  # 首次采样：速率还没有，但不是 0
    assert net["rx_mb"] == 4.8  # 5_000_000 B
    assert net["tx_mb"] == 1.9


def test_net_second_sample_yields_rate(clean_net_cache, monkeypatch):
    monkeypatch.setattr(probe, "_now", lambda: 10.0)
    monkeypatch.setattr(
        probe, "_net_counters", lambda: [{"iface": "eth0", "rx": 0, "tx": 0, "usable": True}]
    )
    probe._net()

    monkeypatch.setattr(probe, "_now", lambda: 12.0)
    monkeypatch.setattr(
        probe,
        "_net_counters",
        lambda: [{"iface": "eth0", "rx": 1_048_576, "tx": 524_288, "usable": True}],
    )
    second = probe._net()

    assert second["rx_mbps"] == 0.5
    assert second["tx_mbps"] == 0.25
    assert second["window_s"] == 2.0


def test_gpu_returns_none_when_nvidia_smi_missing(monkeypatch):
    win32(monkeypatch)
    no_nvml(monkeypatch)
    monkeypatch.setattr(probe.shutil, "which", lambda name: None)

    assert probe._gpu() is None


def test_gpu_parses_nvidia_smi_csv(monkeypatch, clean_gpu_util):
    win32(monkeypatch)
    no_nvml(monkeypatch)
    monkeypatch.setattr(probe.shutil, "which", lambda name: "nvidia-smi")
    monkeypatch.setattr(
        probe.subprocess, "run", lambda *a, **k: FakeCompleted("GeForce GTX 1650 Ti, 0, 134, 4096\n")
    )

    assert probe._gpu() == {
        "name": "GeForce GTX 1650 Ti",
        "util_percent": 0.0,
        "mem_used_mb": 134,
        "mem_total_mb": 4096,
        "source": "nvidia-smi",
        "util_recent_max": 0.0,
        "util_window_s": probe._GPU_UTIL_WINDOW_S,
    }


def test_gpu_nvidia_smi_reports_recent_max_within_window(monkeypatch, clean_gpu_util):
    """瞬时值是 0 但 10 秒内跑过推理：util_recent_max 保留窗口内最高值，不被看成一直空闲。"""
    win32(monkeypatch)
    no_nvml(monkeypatch)
    monkeypatch.setattr(probe.shutil, "which", lambda name: "nvidia-smi")
    outputs = iter(
        ["NVIDIA A100-PCIE-40GB, 93, 32983, 40960\n", "NVIDIA A100-PCIE-40GB, 0, 32983, 40960\n"]
    )
    monkeypatch.setattr(probe.subprocess, "run", lambda *a, **k: FakeCompleted(next(outputs)))

    first = probe._gpu()
    assert first["util_percent"] == 93.0
    assert first["util_recent_max"] == 93.0

    second = probe._gpu()
    assert second["util_percent"] == 0.0
    assert second["util_recent_max"] == 93.0
    assert second["util_window_s"] == probe._GPU_UTIL_WINDOW_S


def test_gpu_util_window_drops_expired_samples(monkeypatch, clean_gpu_util):
    clock = {"now": 100.0}
    monkeypatch.setattr(probe, "_now", lambda: clock["now"])

    assert probe._record_gpu_util(88.0) == 88.0
    clock["now"] = 105.0
    assert probe._record_gpu_util(0.0) == 88.0
    clock["now"] = 111.0  # 100.0 的样本已滑出 10 秒窗口
    assert probe._record_gpu_util(0.0) == 0.0


def test_unix_physical_cores_counts_unique_core_pairs(monkeypatch):
    cpuinfo = "\n\n".join(
        f"processor\t: {i}\nphysical id\t: 0\ncore id\t\t: {i // 2}" for i in range(8)
    ) + "\n"
    monkeypatch.setattr(probe, "_read_text", lambda path: cpuinfo if path == "/proc/cpuinfo" else "")

    assert probe._unix_physical_cores() == 4


def test_unix_physical_cores_none_without_fields(monkeypatch):
    monkeypatch.setattr(probe, "_read_text", lambda path: "processor\t: 0\nmodel name\t: x\n")

    assert probe._unix_physical_cores() is None


def test_cpu_reports_physical_cores_on_unix(monkeypatch):
    monkeypatch.setattr(probe.sys, "platform", "linux")
    monkeypatch.setattr(probe, "_unix_physical_cores", lambda: 20)
    monkeypatch.setattr(probe, "_cpu_usage", lambda: None)

    data = probe._cpu()

    assert data["physical_cores"] == 20
    assert data["cores"] == (probe.os.cpu_count() or 0)


def test_gpu_prefers_nvml_over_nvidia_smi_on_windows(monkeypatch):
    win32(monkeypatch)
    monkeypatch.setattr(probe, "_gpu_nvml", lambda: {"name": "NVIDIA A100", "source": "nvml"})
    monkeypatch.setattr(probe, "_gpu_nvidia_smi", lambda: {"name": "x", "source": "nvidia-smi"})

    assert probe._gpu()["source"] == "nvml"


def test_gpu_linux_uses_sysfs_then_nvidia_smi_and_never_nvml(monkeypatch):
    """Linux 不能主动初始化 NVML：MIG 切换要求 apphub 自身不持有 GPU 句柄。"""
    monkeypatch.setattr(probe.sys, "platform", "linux")

    def nvml_forbidden():
        raise AssertionError("Linux 路径不应调用 NVML")

    monkeypatch.setattr(probe, "_gpu_nvml", nvml_forbidden)
    monkeypatch.setattr(probe, "_gpu_sysfs", lambda: {"name": "amdgpu", "source": "sysfs"})
    monkeypatch.setattr(probe, "_gpu_nvidia_smi", lambda: {"name": "NVIDIA", "source": "nvidia-smi"})

    assert probe._gpu()["source"] == "sysfs"
    monkeypatch.setattr(probe, "_gpu_sysfs", lambda: None)
    assert probe._gpu()["source"] == "nvidia-smi"


def test_short_mig_name_strips_card_prefix():
    assert probe._short_mig_name("NVIDIA A100-PCIE-40GB MIG 3g.20gb") == "3g.20gb"
    assert probe._short_mig_name("2g.10gb") == "2g.10gb"


def test_gpu_nvml_without_library_is_none(monkeypatch):
    monkeypatch.setitem(probe._nvml_cache, "lib", None)
    monkeypatch.setitem(probe._nvml_cache, "loaded", True)

    assert probe._gpu_nvml() is None


def test_gpu_timeout_nonzero_exit_and_garbage_all_fail_to_none(monkeypatch):
    win32(monkeypatch)
    no_nvml(monkeypatch)
    monkeypatch.setattr(probe.shutil, "which", lambda name: "nvidia-smi")

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("nvidia-smi", 2)

    monkeypatch.setattr(probe.subprocess, "run", timeout)
    assert probe._gpu() is None

    monkeypatch.setattr(probe.subprocess, "run", lambda *a, **k: FakeCompleted("", returncode=9))
    assert probe._gpu() is None

    monkeypatch.setattr(
        probe.subprocess, "run", lambda *a, **k: FakeCompleted("不是 CSV 的一行\n\n")
    )
    assert probe._gpu() is None


def test_gpu_na_fields_are_none_not_zero():
    gpu = probe._parse_nvidia_smi("Tesla K80, [N/A], [N/A], 11441\n")

    assert gpu["util_percent"] is None
    assert gpu["mem_used_mb"] is None
    assert gpu["mem_total_mb"] == 11441


def test_gpu_sysfs_reads_amdgpu_counters(tmp_path):
    device = tmp_path / "card0" / "device"
    device.mkdir(parents=True)
    (device / "gpu_busy_percent").write_text("37\n", encoding="utf-8")
    (device / "mem_info_vram_used").write_text("1073741824\n", encoding="utf-8")
    (device / "mem_info_vram_total").write_text("8589934592\n", encoding="utf-8")
    (device / "uevent").write_text("DRIVER=amdgpu\nPCI_ID=1002:73FF\n", encoding="utf-8")

    gpu = probe._gpu_sysfs(tmp_path)

    assert gpu == {
        "name": "amdgpu 1002:73FF",
        "util_percent": 37.0,
        "mem_used_mb": 1024,
        "mem_total_mb": 8192,
        "source": "sysfs",
    }


def test_gpu_sysfs_without_counters_is_none(tmp_path):
    (tmp_path / "card0" / "device").mkdir(parents=True)
    assert probe._gpu_sysfs(tmp_path) is None


def test_snapshot_survives_gpu_and_net_failures(monkeypatch):
    def boom():
        raise OSError("采集接口在这台机器上不可用")

    monkeypatch.setattr(probe, "_gpu", boom)
    monkeypatch.setattr(probe, "_net", boom)

    data = probe.snapshot(Path("."))

    assert set(data) == {"cpu", "mem", "disk", "gpu", "net"}
    # 单项失败只退化成 None：上报线程照常把其余项发出去
    assert data["gpu"] is None
    assert data["net"] is None


def test_build_payload_passes_gpu_and_net_through():
    gpu = {
        "name": "GeForce GTX 1650 Ti",
        "util_percent": 0.0,
        "mem_used_mb": 134,
        "mem_total_mb": 4096,
        "source": "nvidia-smi",
    }
    net = {
        "iface": "以太网",
        "rx_mbps": 0.5,
        "tx_mbps": None,
        "window_s": 2.0,
        "rx_mb": 2914.6,
        "tx_mb": 11.9,
    }

    payload = build_payload(
        ResourceReportConfig(), {"cpu": None, "gpu": gpu, "net": net}, []
    )

    # 原样透传：接收端不校验这两个对象的内部结构，字段含义由本插件自己定义
    assert payload["gpu"] == gpu
    assert payload["net"] == net


# ------------------------------------------------------------- 采集：磁盘
#
# 磁盘分三层：主分区（向后兼容）、各分区用量、读写速率。
# 后两层是「尽力采集」：拿不到就省略，不让上报线程挂掉。


def test_parse_proc_mounts_keeps_only_block_devices():
    text = """\
/dev/nvme0n1p2 / ext4 rw,relatime 0 0
proc /proc proc rw 0 0
tmpfs /run tmpfs rw 0 0
/dev/nvme0n1p2 / ext4 rw,relatime 0 0
/dev/sdb1 /mnt/data\\040disk ext4 rw 0 0
/dev/loop3 /snap/firefox/8863 squashfs ro,nodev 0 0
"""
    rows = probe._parse_proc_mounts(text)

    # 只留真实块设备；重复挂载点去重；\\040 还原成空格；snap 的 loop 镜像不算分区
    assert rows == [("/", "/dev/nvme0n1p2"), ("/mnt/data disk", "/dev/sdb1")]


def test_disk_reports_partitions_and_io(monkeypatch, tmp_path):
    monkeypatch.setattr(
        probe,
        "_collect_partitions",
        lambda: (
            [
                {"mount": "/", "total_gb": 365.6, "used_gb": 29.0, "used_percent": 8},
                {"mount": "/mnt/data", "total_gb": 13700.0, "used_gb": 100.0, "used_percent": 1},
            ],
            2,
        ),
    )
    monkeypatch.setattr(probe, "_mount_of", lambda target: "/")
    monkeypatch.setattr(
        probe, "_disk_io", lambda: {"read_mbps": 0.12, "write_mbps": 0.03, "window_s": 10.0}
    )

    data = probe._disk(tmp_path)

    assert data["mount"]
    assert data["total_gb"] > 0
    assert [row["mount"] for row in data["partitions"]] == ["/", "/mnt/data"]
    assert data["partitions_total"] == 2
    assert data["io"] == {"read_mbps": 0.12, "write_mbps": 0.03, "window_s": 10.0}


def test_disk_omits_partitions_and_io_when_unavailable(monkeypatch, tmp_path):
    monkeypatch.setattr(probe, "_collect_partitions", lambda: None)
    monkeypatch.setattr(probe, "_disk_io", lambda: None)

    data = probe._disk(tmp_path)

    assert set(data) == {"total_gb", "used_gb", "used_percent", "mount"}


def test_rank_partitions_keeps_hot_ones_first():
    """截断不能让「快满的小分区」消失：容量最小但它才是最该报警的。"""
    rows = [
        {"mount": "/bulk", "total_gb": 900.0, "used_gb": 9.0, "used_percent": 1},
        {"mount": "/tiny-hot", "total_gb": 1.0, "used_gb": 0.95, "used_percent": 95},
        {"mount": "/mid", "total_gb": 50.0, "used_gb": 10.0, "used_percent": 20},
    ]

    ranked = probe._rank_partitions(list(rows))

    assert [row["mount"] for row in ranked] == ["/tiny-hot", "/bulk", "/mid"]


def test_disk_keeps_main_mount_when_partitions_truncated(monkeypatch, tmp_path):
    """截断按「快满优先 + 容量降序」，主分区可能被挤出——它必须在列表里，否则前端合计会漏算。"""
    rows = [
        {"mount": f"/bulk{i}", "total_gb": 900.0 - i, "used_gb": 1.0, "used_percent": 1}
        for i in range(probe._MAX_PARTITIONS)
    ]
    monkeypatch.setattr(probe, "_collect_partitions", lambda: (rows, len(rows)))
    monkeypatch.setattr(probe, "_mount_of", lambda target: "/mnt/main")
    monkeypatch.setattr(probe, "_disk_io", lambda: None)

    data = probe._disk(tmp_path)

    mounts = [row["mount"] for row in data["partitions"]]
    assert data["mount"] == "/mnt/main"
    assert "/mnt/main" in mounts
    assert data["partitions_total"] == len(rows)


def test_disk_rate_first_sample_is_none_then_computes(monkeypatch):
    probe._disk_io_last.clear()
    monkeypatch.setattr(probe, "_now", lambda: 10.0)
    first = probe._disk_rate((0, 0))
    assert first["read_mbps"] is None
    assert first["write_mbps"] is None
    assert first["window_s"] == 0.0

    monkeypatch.setattr(probe, "_now", lambda: 12.0)
    second = probe._disk_rate((2 * 1048576, 1048576))
    assert second == {"read_mbps": 1.0, "write_mbps": 0.5, "window_s": 2.0}


def test_disk_rate_counter_rollback_is_baseline(monkeypatch):
    probe._disk_io_last.clear()
    monkeypatch.setattr(probe, "_now", lambda: 10.0)
    probe._disk_rate((100, 100))
    monkeypatch.setattr(probe, "_now", lambda: 12.0)

    reset = probe._disk_rate((10, 10))

    # 计数器倒退（驱动重装/回绕）不能算出负速率，也不能报假的 0
    assert reset["read_mbps"] is None
    assert reset["write_mbps"] is None


def test_disk_rate_short_window_reuses_last_rate(monkeypatch):
    probe._disk_io_last.clear()
    monkeypatch.setattr(probe, "_now", lambda: 10.0)
    probe._disk_rate((0, 0))
    monkeypatch.setattr(probe, "_now", lambda: 12.0)
    full = probe._disk_rate((2 * 1048576, 1048576))
    assert full == {"read_mbps": 1.0, "write_mbps": 0.5, "window_s": 2.0}

    monkeypatch.setattr(probe, "_now", lambda: 12.1)
    short = probe._disk_rate((2 * 1048576 + 900_000, 1048576))
    assert short == full

    # 15.0 时按 3 秒窗口重算：读 3 MiB/3s=1.0；写 1.5 MiB/3s=0.5
    monkeypatch.setattr(probe, "_now", lambda: 15.0)
    later = probe._disk_rate((5 * 1048576, 2_621_440))
    assert later["window_s"] == 3.0
    assert later["read_mbps"] == 1.0
    assert later["write_mbps"] == 0.5


def test_disk_rate_short_window_without_cached_rate_keeps_baseline(monkeypatch):
    probe._disk_io_last.clear()
    monkeypatch.setattr(probe, "_now", lambda: 10.0)
    probe._disk_rate((0, 0))
    monkeypatch.setattr(probe, "_now", lambda: 10.1)
    short = probe._disk_rate((900_000, 0))
    assert short == {"read_mbps": None, "write_mbps": None, "window_s": 0.0}

    monkeypatch.setattr(probe, "_now", lambda: 12.0)
    later = probe._disk_rate((2 * 1048576, 0))
    assert later["window_s"] == 2.0
    assert later["read_mbps"] == 1.0


def test_disk_rate_without_counters_is_none():
    assert probe._disk_rate(None) is None


def test_parse_diskstats_counts_whole_disks_only():
    text = """\
   8       0 sda 100 0 2048 0 50 0 1024 0 0 0 0
   8       1 sda1 90 0 1900 0 40 0 900 0 0 0 0
 259       0 nvme0n1 10 0 100 0 5 0 50 0 0 0 0
"""
    total = probe._parse_diskstats(text, {"sda", "nvme0n1"})

    # 分区 sda1 跳过（否则同一份 IO 被记两次）；单位是 512 B 扇区
    assert total == ((2048 + 100) * 512, (1024 + 50) * 512)


def test_parse_diskstats_without_known_disks_is_none():
    assert probe._parse_diskstats("   8       1 sda1 1 0 1 0 1 0 1 0 0 0 0\n", {"sda"}) is None
