"""`PluginsStateStore`：默认结构、原子写 + .bak、指纹冲突 6035、update 重入（Task 1.3）。"""

from __future__ import annotations

import hashlib
import json
import threading

import pytest

from apphub.adapters.outbound.pluginhost.state_store import (
    PluginsStateStore,
    atomic_write_json,
    default_state,
    file_fingerprint,
)
from apphub.application.shared.errors import CODE_PLUGIN_CONFIG_CONFLICT, AppError


def test_default_state_structure():
    assert default_state() == {
        "profile": "",
        "plugins": {},
        "preferred_providers": {},
        "route_overrides": {},
    }
    # 每次返回独立对象，避免调用方改默认值污染后续
    first = default_state()
    first["plugins"]["x"] = {}
    assert default_state()["plugins"] == {}


def test_missing_file_returns_defaults(tmp_path):
    store = PluginsStateStore(tmp_path / "plugins-state.json")
    assert store.exists() is False
    assert store.get() == default_state()
    assert store.fingerprint() == ""
    assert store.plugin("demo") == {
        "enabled": False,
        "consent_digest": None,
        "pinned": False,
        "origin": "manual",
        "install_refs": [],
    }
    assert store.reload() == default_state()


def test_save_normalizes_and_writes_atomically(tmp_path):
    path = tmp_path / "data" / "plugins-state.json"
    store = PluginsStateStore(path)
    state = default_state()
    state["profile"] = "ops"
    state["plugins"]["p1"] = {
        "enabled": 1,
        "consent_digest": "",
        "pinned": 1,
        "origin": "",
        "install_refs": ["inst-1", 2],
        "extra": "应被丢弃",
    }
    state["preferred_providers"] = {"svc": "p1", "bad": 1, "empty": ""}
    state["route_overrides"] = {"/events": "p2"}
    state["unknown_top"] = "应被丢弃"

    fingerprint = store.save(state)
    assert fingerprint == file_fingerprint(path) == store.fingerprint()
    assert path.is_file()
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert on_disk["profile"] == "ops"
    assert on_disk["plugins"]["p1"] == {
        "enabled": True,
        "consent_digest": None,
        "pinned": True,
        "origin": "manual",
        "install_refs": ["inst-1", "2"],
    }
    assert on_disk["preferred_providers"] == {"svc": "p1"}
    assert on_disk["route_overrides"] == {"/events": "p2"}
    assert "unknown_top" not in on_disk
    assert store.plugin("p1")["enabled"] is True

    # get 返回深拷贝：调用方乱改不污染内存状态
    snapshot = store.get()
    snapshot["plugins"]["p1"]["enabled"] = False
    snapshot["route_overrides"]["/events"] = "tampered"
    assert store.plugin("p1")["enabled"] is True
    assert store.get()["route_overrides"] == {"/events": "p2"}

    # reload 重新读文件，能看到外部修改
    on_disk["profile"] = "bare"
    path.write_text(json.dumps(on_disk, ensure_ascii=False), encoding="utf-8")
    assert store.reload()["profile"] == "bare"


def test_atomic_write_json_creates_bak_and_stable_digest(tmp_path):
    path = tmp_path / "state.json"
    first_payload = {"a": 1}
    first_fp = atomic_write_json(path, first_payload)
    expected = hashlib.sha256(
        json.dumps(first_payload, ensure_ascii=False, indent=2).encode("utf-8")
    ).hexdigest()
    assert first_fp == expected == file_fingerprint(path)
    bak = path.with_name("state.json.bak")
    assert not bak.exists()

    second_payload = {"a": 2}
    atomic_write_json(path, second_payload)
    assert bak.is_file()
    assert json.loads(bak.read_text(encoding="utf-8")) == first_payload
    assert json.loads(path.read_text(encoding="utf-8")) == second_payload
    # 临时文件不残留
    assert list(tmp_path.glob(".state.json.tmp*")) == []


def test_fingerprint_conflict_6035(tmp_path):
    path = tmp_path / "plugins-state.json"
    store = PluginsStateStore(path)
    fp = store.save(default_state())
    content = path.read_text(encoding="utf-8")

    with pytest.raises(AppError) as excinfo:
        store.save({"profile": "bare"}, expected_fingerprint="wrong")
    assert excinfo.value.code == CODE_PLUGIN_CONFIG_CONFLICT
    assert path.read_text(encoding="utf-8") == content

    # 外部篡改后旧指纹失效
    path.write_text(content + "\n", encoding="utf-8")
    with pytest.raises(AppError) as excinfo:
        store.update(lambda state: state["plugins"].update({}), expected_fingerprint=fp)
    assert excinfo.value.code == CODE_PLUGIN_CONFIG_CONFLICT

    # 用最新文件指纹可正常写入
    store.save({"profile": "standard"}, expected_fingerprint=store.fingerprint())
    assert store.get()["profile"] == "standard"


def test_update_mutates_atomically_and_failure_leaves_state_untouched(tmp_path):
    path = tmp_path / "plugins-state.json"
    store = PluginsStateStore(path)
    store.save(default_state())

    def enable_p1(state):
        state["plugins"]["p1"] = {
            "enabled": True,
            "consent_digest": "abc",
            "pinned": False,
            "origin": "manual",
            "install_refs": [],
        }

    updated = store.update(enable_p1, expected_fingerprint=store.fingerprint())
    assert updated["plugins"]["p1"]["enabled"] is True
    assert updated["plugins"]["p1"]["consent_digest"] == "abc"
    assert json.loads(path.read_text(encoding="utf-8"))["plugins"]["p1"]["enabled"] is True

    before = path.read_text(encoding="utf-8")

    def boom(_state):
        raise RuntimeError("mutator 失败")

    with pytest.raises(RuntimeError, match="mutator 失败"):
        store.update(boom)
    assert path.read_text(encoding="utf-8") == before
    assert store.get()["plugins"]["p1"]["enabled"] is True


def test_update_reentrant_read_inside_mutator(tmp_path):
    store = PluginsStateStore(tmp_path / "plugins-state.json")
    store.save({"profile": "bare", "plugins": {}, "preferred_providers": {}, "route_overrides": {}})
    seen: dict = {}

    def mutator(state):
        # RLock 可重入：在 update 的 mutator 里再读同一 store 不会死锁
        seen["old_profile"] = store.get()["profile"]
        seen["old_plugin"] = store.plugin("p1")["enabled"]
        state["plugins"]["p1"] = {
            "enabled": True,
            "consent_digest": None,
            "pinned": False,
            "origin": "manual",
            "install_refs": [],
        }

    result = store.update(mutator)
    assert seen == {"old_profile": "bare", "old_plugin": False}
    assert result["plugins"]["p1"]["enabled"] is True


def test_update_concurrent_threads_are_serialized(tmp_path):
    store = PluginsStateStore(tmp_path / "plugins-state.json")
    store.save(default_state())
    errors: list[BaseException] = []

    def worker(worker_id: int):
        try:
            for index in range(10):
                def mutate(state, key=f"/r{worker_id}-{index}"):
                    state["route_overrides"][key] = "p1"

                store.update(mutate)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert not errors
    assert all(not thread.is_alive() for thread in threads)

    final = store.get()
    assert len(final["route_overrides"]) == 40
    on_disk = json.loads((tmp_path / "plugins-state.json").read_text(encoding="utf-8"))
    assert len(on_disk["route_overrides"]) == 40
