"""传输模块依赖端口。"""

from __future__ import annotations

from typing import Protocol


class TransferStorePort(Protocol):
    def insert(self, row: dict) -> None: ...

    def get(self, task_id: str) -> dict | None: ...

    def list_tasks(self) -> list[dict]: ...

    def find_reusable(self, source_id: str, app_key: str, version: str) -> dict | None: ...

    def next_queued(self) -> dict | None: ...

    def update(self, task_id: str, **fields) -> None: ...

    def update_progress(
        self, task_id: str, *, received_bytes: int, total_bytes: int, speed_bps: float
    ) -> bool: ...

    def delete_clearable(
        self, ids: list[str], *, exclude_ids: list[str] | None = None
    ) -> int: ...


__all__ = ["TransferStorePort"]
