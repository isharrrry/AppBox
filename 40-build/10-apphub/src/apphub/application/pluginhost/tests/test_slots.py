"""槽位求值五值 mode、核心槽保护与冲突诊断（计划 §4.2/§4.3，Task 1.2）。"""

from __future__ import annotations

import pytest

from apphub.application.pluginhost import model as M
from apphub.application.pluginhost.slots import SlotRegistry


def contribution(
    slot: str = "shell.topbar.status",
    mode: str = "append",
    *,
    priority: float = 100,
    entry_mode: str = "component",
    export: str = "default",
) -> M.SlotContribution:
    return M.SlotContribution(
        slot=slot,
        mode=mode,
        priority=priority,
        entry_mode=entry_mode,
        component_export=export,
    )


def test_append_and_prepend_order():
    slots = SlotRegistry()
    assert slots.apply("a", contribution(export="A")) is True
    assert slots.apply("b", contribution(export="B")) is True
    assert slots.apply("c", contribution(mode="prepend", export="C")) is True
    assert slots.apply("d", contribution(mode="prepend", export="D")) is True

    entries = slots.entries_for("shell.topbar.status")
    # append 保持登记顺序；prepend 插到最前面（后 prepend 的更靠前）
    assert [entry.component_export for entry in entries] == ["D", "C", "A", "B"]
    assert [entry.owner for entry in entries] == ["d", "c", "a", "b"]
    assert entries[0].to_dict() == {
        "pluginId": "d",
        "slot": "shell.topbar.status",
        "mode": "prepend",
        "priority": 100.0,
        "entryMode": "component",
        "componentExport": "D",
    }


def test_replace_claims_slot_and_rejects_later_entries_with_6030():
    slots = SlotRegistry()
    assert slots.apply("a", contribution(export="A")) is True
    assert slots.apply("b", contribution(mode="replace", export="B")) is True

    entries = slots.entries_for("shell.topbar.status")
    assert [(entry.owner, entry.injection_mode) for entry in entries] == [("b", "replace")]

    # 被 replace 占据后，后续任何 mode 条目都拒载、记 6030，但 apply 本身不抛异常
    for owner, mode in (("c", "append"), ("d", "prepend"), ("e", "replace"), ("f", "block"), ("g", "hide")):
        assert slots.apply(owner, contribution(mode=mode, export="X")) is False

    assert [entry.owner for entry in slots.entries_for("shell.topbar.status")] == ["b"]
    diags = [item for item in slots.diagnostics if item["slot"] == "shell.topbar.status"]
    assert len(diags) == 5
    assert {item["code"] for item in diags} == {6030}
    assert "已被 b 占据" in diags[0]["message"]


def test_block_clears_entries_and_claims_without_own_entry():
    slots = SlotRegistry()
    slots.apply("a", contribution(export="A"))
    assert slots.apply("b", contribution(mode="block")) is True
    assert slots.entries_for("shell.topbar.status") == []
    assert slots.apply("c", contribution(export="C")) is False
    assert slots.diagnostics[-1]["code"] == 6030


def test_hide_clears_entries_without_claiming_slot():
    slots = SlotRegistry()
    slots.apply("a", contribution(export="A"))
    assert slots.apply("b", contribution(mode="hide", export="")) is True
    assert slots.entries_for("shell.topbar.status") == []
    # hide 不占槽，后续 append 仍可生效
    assert slots.apply("c", contribution(export="C")) is True
    assert [entry.owner for entry in slots.entries_for("shell.topbar.status")] == ["c"]


@pytest.mark.parametrize("mode", ["replace", "block", "hide"])
@pytest.mark.parametrize("slot", sorted(M.CORE_SLOTS))
def test_core_slots_reject_replace_block_hide_and_keep_existing(slot, mode):
    slots = SlotRegistry()
    assert slots.apply("core", contribution(slot=slot, mode="append", export="Core")) is True

    assert slots.apply("rogue", contribution(slot=slot, mode=mode, export="R")) is False
    # 核心槽既有条目不能被违规条目清掉
    assert [entry.owner for entry in slots.entries_for(slot)] == ["core"]
    assert slots.diagnostics[-1]["code"] == 6030
    assert slots.diagnostics[-1]["plugin_id"] == "rogue"
    assert "核心槽" in slots.diagnostics[-1]["message"]


@pytest.mark.parametrize("mode", ["append", "prepend"])
@pytest.mark.parametrize("slot", sorted(M.CORE_SLOTS))
def test_core_slots_allow_append_prepend(slot, mode):
    slots = SlotRegistry()
    assert slots.apply("p", contribution(slot=slot, mode=mode, export="X")) is True
    assert len(slots.entries_for(slot)) == 1
    assert slots.diagnostics == []


def test_remove_owner_clears_entries_and_releases_claim():
    slots = SlotRegistry()
    slots.apply("a", contribution(export="A"))
    slots.apply("b", contribution(export="B"))
    slots.remove_owner("a")
    assert [entry.owner for entry in slots.entries_for("shell.topbar.status")] == ["b"]

    # 占槽者被移除后，claim 释放，其他插件可重新 replace
    slots.apply("c", contribution(mode="replace", export="C"))
    assert slots.apply("d", contribution(export="D")) is False
    slots.remove_owner("c")
    assert slots.entries_for("shell.topbar.status") == []
    assert slots.apply("d", contribution(export="D")) is True
    assert [entry.owner for entry in slots.entries_for("shell.topbar.status")] == ["d"]


def test_all_slots_returns_dict_view():
    slots = SlotRegistry()
    slots.apply("a", contribution(slot="shell.topbar.status", export="A"))
    slots.apply("b", contribution(slot="shell.topbar.actions", export="B"))
    snapshot = slots.all_slots()
    assert set(snapshot) == {"shell.topbar.status", "shell.topbar.actions"}
    assert snapshot["shell.topbar.status"][0]["pluginId"] == "a"
    assert snapshot["shell.topbar.actions"][0]["componentExport"] == "B"
