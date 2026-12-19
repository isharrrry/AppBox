"""Outbound adapter entry: implementation lives in application/repositories/client.py."""

from __future__ import annotations

from apphub_apps_lib.repositories.client import (
    DEFAULT_TIMEOUT,
    USER_AGENT,
    appbox_download_url,
    fetch_appbox_catalog,
    fetch_native_catalog,
    http_get,
    load_appbox_catalog,
    load_native_catalog,
    native_package_url,
    parse_appbox_catalog,
    parse_config_text,
)

__all__ = [
    "USER_AGENT",
    "DEFAULT_TIMEOUT",
    "http_get",
    "fetch_appbox_catalog",
    "parse_appbox_catalog",
    "load_appbox_catalog",
    "appbox_download_url",
    "fetch_native_catalog",
    "load_native_catalog",
    "native_package_url",
    "parse_config_text",
]
