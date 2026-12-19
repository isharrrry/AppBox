"""槽位求值（§3/§4.2 五值 mode + 核心槽保护）。

- `append` / `prepend`：追加/前插条目；
- `replace` / `block`：先到先得占据槽位（后到条目拒载并记 6030 诊断）；
- `hide`：清空可见条目（不占槽）；
- 核心槽（CORE_SLOTS）禁止 replace/block/hide：拒载并记 6030，**插件本身仍保持 active**；
- 非核心槽冲突只拒条目并留诊断，不抛异常拖垮插件。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass

from apphub.application.pluginhost import model as M


@dataclass
class SlotEntry:
    owner: str
    slot: str
    injection_mode: str
    priority: float
    entry_mode: str
    component_export: str
    order: int

    def to_dict(self) -> dict:
        return {
            "pluginId": self.owner,
            "slot": self.slot,
            "mode": self.injection_mode,
            "priority": self.priority,
            "entryMode": self.entry_mode,
            "componentExport": self.component_export,
        }


class SlotRegistry:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._entries: dict[str, list[SlotEntry]] = {}
        self._claimed: dict[str, str] = {}
        self._seq = 0
        self.diagnostics: list[dict] = []

    def _diag(self, owner: str, code: int, message: str, slot: str = "") -> None:
        self.diagnostics.append(
            {"plugin_id": owner, "code": code, "message": message, "slot": slot}
        )

    def apply(self, owner: str, contribution: M.SlotContribution) -> bool:
        """登记一条槽位贡献；返回是否生效（被拒时记诊断，不抛异常）。"""
        slot = contribution.slot
        mode = contribution.mode
        with self._lock:
            if slot in M.CORE_SLOTS and mode in ("replace", "block", "hide"):
                self._diag(owner, 6030, f"核心槽 {slot} 禁止 {mode}，条目已拒载", slot)
                return False
            if slot in self._claimed and mode in ("append", "prepend", "replace", "block", "hide"):
                # 被 replace/block 占据后，后面任何条目都拒载（先到先得）
                self._diag(
                    owner,
                    6030,
                    f"槽位 {slot} 已被 {self._claimed[slot]} 占据，{mode} 条目拒载",
                    slot,
                )
                return False
            if mode == "replace":
                self._entries[slot] = []
                self._claimed[slot] = owner
            elif mode == "block":
                self._entries[slot] = []
                self._claimed[slot] = owner
                return True
            elif mode == "hide":
                self._entries[slot] = []
                return True
            self._seq += 1
            entry = SlotEntry(
                owner=owner,
                slot=slot,
                injection_mode=mode,
                priority=contribution.priority,
                entry_mode=contribution.entry_mode,
                component_export=contribution.component_export,
                order=self._seq,
            )
            bucket = self._entries.setdefault(slot, [])
            if mode == "prepend":
                bucket.insert(0, entry)
            else:
                bucket.append(entry)
            return True

    def entries_for(self, slot: str) -> list[SlotEntry]:
        with self._lock:
            return list(self._entries.get(slot, []))

    def all_slots(self) -> dict[str, list[dict]]:
        with self._lock:
            return {slot: [entry.to_dict() for entry in items] for slot, items in self._entries.items()}

    def remove_owner(self, owner: str) -> None:
        with self._lock:
            for slot, items in list(self._entries.items()):
                self._entries[slot] = [entry for entry in items if entry.owner != owner]
            for slot, claimed_by in list(self._claimed.items()):
                if claimed_by == owner:
                    self._claimed.pop(slot, None)
                    self._entries[slot] = []


__all__ = ["SlotRegistry", "SlotEntry"]
