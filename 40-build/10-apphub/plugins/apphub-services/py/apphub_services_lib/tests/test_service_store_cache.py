"""服务清单读写优化：缓存命中不重解析、写入原子替换、修订号递增。"""

from pathlib import Path

import apphub_services_lib.services.service_store as store_module
from apphub_services_lib.services.service_store import HEADER, ServiceStore

BASELINE = """\
services:
  - id: mod-a
    label: A
    group: 演示
    modes:
      run:
        cwd: .
        cmd: python a.py
        ports: [5085]
"""


def _make_store(tmp_path: Path) -> tuple[ServiceStore, Path, Path]:
    baseline = tmp_path / "services.yaml"
    local = tmp_path / "services.local.yaml"
    baseline.write_text(BASELINE, encoding="utf-8")
    return ServiceStore(baseline, local), baseline, local


def test_snapshot_uses_cache_when_files_unchanged(tmp_path, monkeypatch):
    store, _, _ = _make_store(tmp_path)
    calls = {"n": 0}
    original = store_module.load_yaml

    def counting(text):
        calls["n"] += 1
        return original(text)

    monkeypatch.setattr(store_module, "load_yaml", counting)

    first = store.snapshot()
    after_first = calls["n"]
    assert first["baseline_count"] == 1
    assert after_first == 1

    for _ in range(5):
        assert store.snapshot()["baseline_count"] == 1
    assert calls["n"] == after_first, "文件没变时不该重复解析 YAML"


def test_external_file_change_invalidates_cache(tmp_path, monkeypatch):
    store, _, local = _make_store(tmp_path)
    first = store.snapshot()
    assert first["local_count"] == 0

    # 手改本地文件：下一次读取必须看到新内容，而不是旧缓存。
    local.write_text(
        HEADER + "services:\n  - id: hand-made\n    label: 手改\n    modes:\n      run:\n"
        "        cwd: .\n        cmd: echo hi\n",
        encoding="utf-8",
    )
    second = store.snapshot()
    assert any(item["id"] == "hand-made" for item in second["services"])


def test_write_is_atomic_and_bumps_revision(tmp_path):
    store, baseline, local = _make_store(tmp_path)
    before_baseline = baseline.read_bytes()
    revision = store.revision()

    store.create(
        {
            "id": "new-one",
            "label": "新条目",
            "modes": {"run": {"cwd": ".", "cmd": "python x.py"}},
        }
    )
    assert store.revision() == revision + 1
    assert baseline.read_bytes() == before_baseline, "基线清单一个字节都不该动"
    assert local.is_file()
    assert not local.with_name(local.name + ".tmp").exists(), "落盘不应留下临时文件"
    assert store.snapshot()["local_count"] == 1

    # token 变化能让组合根判断是否需要重新生成 ConsoleConfig
    token_before = store.cache_token()
    store.update("new-one", {"label": "改个名"})
    assert store.cache_token() != token_before
