"""应用模块对出站存储的端口定义（用于说明依赖面，实现见 sqlite_catalog/apps_store.py）。"""

from __future__ import annotations

from typing import Any, Protocol


class AppsRepositoryPort(Protocol):
    def list_apps(self) -> list[dict]: ...

    def get_app(self, app_id: str) -> dict | None: ...

    def list_installs(self, app_id: str) -> list[dict]: ...

    def get_install(self, install_id: str) -> dict | None: ...

    def get_active_install_id(self, app_id: str) -> str: ...

    def set_active_install(self, app_id: str, install_id: str) -> None: ...

    def insert_app(self, row: dict) -> None: ...

    def update_app(self, app_id: str, **fields: Any) -> None: ...

    def insert_install(self, row: dict) -> None: ...

    def update_install(self, install_id: str, **fields: Any) -> None: ...

    def find_install(
        self,
        *,
        app_id: str,
        version: str,
        source_id: str | None = None,
        install_path: str | None = None,
    ) -> dict | None: ...


__all__ = ["AppsRepositoryPort"]
