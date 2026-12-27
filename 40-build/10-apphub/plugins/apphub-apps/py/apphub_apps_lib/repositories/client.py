"""资源源 HTTP/文件读取与配置文本解析（P4）。

两类源协议：
- appbox：读工作区里的 ``ConfigAppList.yml``，字段与旧 AppBox 的 AppItem 对齐；
- native：读 ``/v1/catalog?page=&page_size=`` 分页 JSON。

所有 HTTP 请求都用标准库 ``urllib.request``，带超时并把异常统一映射成
``AppError``；不依赖 requests，也不访问公网（测试全部走本地假源）。
"""

from __future__ import annotations

import hashlib
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from apphub.application.shared.urls import ascii_http_url, open_repository_url
from apphub.application.shared.errors import (
    CODE_BAD_REQUEST,
    CODE_CONFIG_INVALID,
    CODE_INTERNAL,
    CODE_NOT_FOUND,
    CODE_REPO_AUTH,
    AppError,
)
from apphub.plugin_sdk import load_yaml
from apphub_apps_lib.dingtalk.space import (
    is_known_space_type,
    is_wiki_space_type,
    normalize_space_type,
)

USER_AGENT = "apphub/0.1"
DEFAULT_TIMEOUT = 15.0

_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")


def _is_http(url: str) -> bool:
    return str(url).lower().startswith(("http://", "https://"))


def _is_file_url(url: str) -> bool:
    return str(url).lower().startswith("file://")


def _local_path_from_url(url: str) -> Path:
    text = str(url or "").strip()
    if _is_file_url(text):
        parsed = urllib.parse.urlparse(text)
        raw = urllib.parse.unquote(parsed.path)
        # Windows 的 file:///C:/x 会得到 /C:/x，去掉前导斜杠。
        if re.match(r"^/[A-Za-z]:", raw):
            raw = raw[1:]
        return Path(raw)
    return Path(text).expanduser()


def _decode_text(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("gb18030", "replace")


def _map_http_status(status: int, url: str, detail: str = "") -> None:
    """把非 2xx 状态映射成业务错误。"""
    suffix = f"：{detail}" if detail else ""
    if status in (401, 403):
        raise AppError(
            CODE_REPO_AUTH,
            f"资源源鉴权失败（HTTP {status}）{suffix}",
            field="repositories",
        )
    if status == 404:
        raise AppError(
            CODE_NOT_FOUND, f"资源源接口不存在（HTTP 404）：{url}{suffix}", field="repositories"
        )
    raise AppError(
        CODE_BAD_REQUEST,
        f"资源源返回异常状态（HTTP {status}）：{url}{suffix}",
        field="repositories",
    )


def http_get(
    url: str,
    *,
    token: str = "",
    headers: dict[str, str] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict:
    """发一次 GET，返回 ``{status, body, headers}``；304 也作为正常结果返回。

    认证头只放 ``Authorization: Bearer``，不把令牌写进 URL。
    """
    request_headers = {"User-Agent": USER_AGENT}
    for key, value in (headers or {}).items():
        if value:
            request_headers[str(key)] = str(value)
    request = urllib.request.Request(ascii_http_url(url), headers=request_headers, method="GET")
    if token:
        request.add_unredirected_header("Authorization", f"Bearer {token}")
    try:
        with open_repository_url(request, timeout=timeout) as response:
            body = response.read()
            return {
                "status": int(getattr(response, "status", 200)),
                "body": body,
                "headers": {k.lower(): v for k, v in response.headers.items()},
            }
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            result = {
                "status": 304,
                "body": b"",
                "headers": {k.lower(): v for k, v in (exc.headers or {}).items()},
            }
            exc.close()
            return result
        detail = ""
        try:
            # 部分旧 AppBox 的 404 没有 Content-Length，等待正文会卡到超时。
            if exc.headers.get("Content-Length") or exc.headers.get("Transfer-Encoding"):
                detail = exc.read(300).decode("utf-8", "replace").strip()
        except Exception:  # noqa: BLE001
            detail = ""
        exc.close()
        _map_http_status(int(exc.code), url, detail)
        raise  # pragma: no cover - _map_http_status 必抛
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, TimeoutError) or "timed out" in str(reason).lower():
            raise AppError(CODE_INTERNAL, f"请求资源源超时：{url}", field="repositories") from exc
        raise AppError(
            CODE_INTERNAL, f"无法连接资源源：{url}（{reason}）", field="repositories"
        ) from exc
    except TimeoutError as exc:
        raise AppError(CODE_INTERNAL, f"请求资源源超时：{url}", field="repositories") from exc
    except OSError as exc:
        raise AppError(
            CODE_INTERNAL, f"读取资源源失败：{url}（{exc}）", field="repositories"
        ) from exc


# ------------------------------------------------------------- 旧 AppBox 源


def _ci_get(mapping: dict, *names: str, default: Any = "") -> Any:
    """大小写不敏感地从映射里取第一个命中的键（兼容旧 C# YamlDotNet 输出）。"""
    if not isinstance(mapping, dict):
        return default
    lowered = {str(key).lower(): value for key, value in mapping.items()}
    for name in names:
        key = name.lower()
        if key in lowered and lowered[key] is not None:
            return lowered[key]
    return default


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _appbox_config_url(url: str) -> str:
    """把源地址规范到 ConfigAppList.yml 的完整地址（支持目录或清单直链）。"""
    text = str(url or "").strip()
    if not text:
        raise AppError(CODE_BAD_REQUEST, "资源源地址不能为空", field="repositories")
    if _is_http(text):
        parsed = urllib.parse.urlparse(text)
        path = parsed.path.rstrip("/")
        if path.lower().endswith(("configapplist.yml", "configapplist.yaml")):
            return ascii_http_url(text)
        new_path = (path or "") + "/ConfigAppList.yml"
        return ascii_http_url(urllib.parse.urlunparse(parsed._replace(path=new_path)))
    if _is_file_url(text):
        base = _local_path_from_url(text)
    else:
        base = Path(text).expanduser()
    if base.name.lower() in ("configapplist.yml", "configapplist.yaml"):
        return str(base)
    return str(base / "ConfigAppList.yml")


def fetch_appbox_catalog(
    url: str,
    token: str = "",
    *,
    etag: str = "",
    last_modified: str = "",
    timeout: float = DEFAULT_TIMEOUT,
) -> dict:
    """读取旧 AppBox 目录原文（支持条件 GET / 本地目录）。

    返回：``{status, not_modified, content, content_sha, etag, last_modified, url}``。
    """
    target = _appbox_config_url(url)
    if _is_http(target):
        headers: dict[str, str] = {}
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified
        response = http_get(target, token=token, headers=headers, timeout=timeout)
        status = response["status"]
        headers_out = response["headers"]
        if status == 304:
            return {
                "status": 304,
                "not_modified": True,
                "content": "",
                "content_sha": "",
                "etag": headers_out.get("etag") or etag,
                "last_modified": headers_out.get("last-modified") or last_modified,
                "url": target,
            }
        body = response["body"]
        return {
            "status": status,
            "not_modified": False,
            "content": _decode_text(body),
            "content_sha": hashlib.sha256(body).hexdigest(),
            "etag": headers_out.get("etag") or "",
            "last_modified": headers_out.get("last-modified") or "",
            "url": target,
        }

    path = _local_path_from_url(target)
    if not path.is_file():
        raise AppError(CODE_NOT_FOUND, f"旧 AppBox 目录不存在：{path}", field="repositories")
    try:
        body = path.read_bytes()
    except OSError as exc:
        raise AppError(CODE_INTERNAL, f"读取旧 AppBox 目录失败：{path}（{exc}）", field="repositories") from exc
    return {
        "status": 200,
        "not_modified": False,
        "content": _decode_text(body),
        "content_sha": hashlib.sha256(body).hexdigest(),
        "etag": "",
        "last_modified": "",
        "url": target,
    }


def _item_dates(entry: dict) -> dict[str, str]:
    # 旧清单没有强制时间字段。保留源的时间精度，避免替没有时区的日期猜 UTC。
    result = {}
    for key, aliases in {
        "published_at": ("PublishedAt", "PublishTime", "CreateTime", "CreatedAt", "created_at"),
        "updated_at": ("UpdatedAt", "UpdateTime", "ModifiedTime", "LastWriteTime"),
    }.items():
        value = _ci_get(entry, key, *aliases)
        if value and not isinstance(value, (dict, list, bool)):
            result[key] = str(value).strip()[:64]
    return result


def parse_appbox_catalog(text: str) -> list[dict]:
    """解析 ConfigAppList.yml 为统一目录条目列表。"""
    try:
        raw = load_yaml(text) if str(text or "").strip() else None
    except Exception as exc:  # noqa: BLE001 - YAML 解析错误统一成业务错误
        raise AppError(CODE_BAD_REQUEST, f"旧 AppBox 目录不是合法 YAML：{exc}", field="repositories") from exc

    entries: Any
    if isinstance(raw, list):
        entries = raw
    elif isinstance(raw, dict):
        entries = _ci_get(raw, "AppList", "applist", "apps", "items", default=[])
    else:
        entries = []
    if not isinstance(entries, list):
        raise AppError(CODE_BAD_REQUEST, "旧 AppBox 目录缺少 AppList 列表", field="repositories")

    items: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        uri = str(_ci_get(entry, "Uri", "app_key", "UriKey", default="") or "").strip()
        name = str(_ci_get(entry, "Name", "name", default="") or "").strip()
        version = str(_ci_get(entry, "Version", "version", default="") or "").strip() or "1.0"
        init_file = str(_ci_get(entry, "InitFile", "init_file", default="") or "").strip()
        app_key = uri or name or Path(init_file).stem or f"app-{index + 1}"
        key = (app_key, version)
        if key in seen:
            # 旧清单里同 Uri+版本可能重复；保留后出现的（旧 UI 也是倒序覆盖）。
            items = [item for item in items if (item["app_key"], item["version"]) != key]
        seen.add(key)
        item_type = _to_int(_ci_get(entry, "AppItemTypeCode", "item_type", default=0), 0)
        category = str(_ci_get(entry, "Category", "category", default="") or "").strip()
        description = str(_ci_get(entry, "Description", "description", default="") or "").strip()
        size = _ci_get(entry, "Size", "size_text", default="")
        size_text = str(size or "").strip()
        icon = str(_ci_get(entry, "IconDept", "IconFile", "icon", default="") or "").strip()
        digest = str(_ci_get(entry, "Digest", "Sha256", "sha256", default="") or "").strip()
        extra = _item_dates(entry)
        # AppBox 目录的可选提示位：只作为仓库卡片的「含插件」徽标，不参与真正部署判定。
        hint_raw = _ci_get(entry, "AppHubPlugin", "plugin_hint", default=False)
        if isinstance(hint_raw, bool):
            plugin_hint = hint_raw
        elif isinstance(hint_raw, (int, float)):
            plugin_hint = hint_raw != 0
        elif isinstance(hint_raw, str):
            plugin_hint = hint_raw.strip().lower() in ("true", "1", "yes", "y", "on")
        else:
            plugin_hint = False
        extra["plugin_hint"] = bool(plugin_hint)
        items.append(
            {
                "app_key": app_key,
                "version": version,
                "name": name or app_key,
                "category": category,
                "description": description,
                "init_file": init_file,
                "item_type": item_type,
                "size_text": size_text,
                "icon": icon,
                "digest": digest,
                "extra": extra,
            }
        )
    return items


def load_appbox_catalog(
    url: str,
    token: str = "",
    *,
    etag: str = "",
    last_modified: str = "",
    timeout: float = DEFAULT_TIMEOUT,
) -> dict:
    """读取并解析旧 AppBox 目录；保留条件 GET/摘要元信息供调用方做缓存。"""
    fetched = fetch_appbox_catalog(
        url, token, etag=etag, last_modified=last_modified, timeout=timeout
    )
    items = [] if fetched["not_modified"] else parse_appbox_catalog(fetched["content"])
    return {**fetched, "items": items}


def _quote_path(name: str) -> str:
    return urllib.parse.quote(str(name).replace("\\", "/"), safe="/._-~")


def appbox_download_url(
    base_url: str,
    app_key: str,
    version: str,
    *,
    item_type: int = 0,
    init_file: str = "",
) -> str:
    """按旧 AppBox 规则拼包地址：应用/应用包是 ``<Uri>_<Version>.zip``，其余是 InitFile。"""
    base = str(base_url or "").strip()
    if item_type in (0, 3) or not init_file:
        name = f"{app_key}_{version}.zip"
    else:
        name = str(init_file)
    if _is_http(base):
        config = urllib.parse.urlsplit(_appbox_config_url(base))
        path = config.path.rstrip("/").rsplit("/", 1)[0] + "/" + _quote_path(name)
        return ascii_http_url(config._replace(path=path, fragment="").geturl())
    if _is_file_url(base):
        return base.rstrip("/") + "/" + _quote_path(name)
    # 本地目录：保留平台路径分隔符，方便后续直接按本地文件读取。
    return str(Path(base) / name)


# ------------------------------------------------------------- native 源


def _join_native_base(url: str, path: str) -> str:
    base = str(url or "").strip().rstrip("/")
    if not base:
        return path
    if base.lower().endswith("/v1/catalog") or base.lower().endswith("/v1"):
        # 也允许用户把地址填到 /v1/catalog 或 /v1。
        parsed = urllib.parse.urlparse(base)
        if parsed.path.lower().endswith("/v1/catalog"):
            root_path = parsed.path[: -len("/v1/catalog")]
        else:
            root_path = parsed.path[: -len("/v1")]
        return urllib.parse.urlunparse(
            parsed._replace(path=root_path + "/" + path.lstrip("/"))
        )
    return base + "/" + path.lstrip("/")


def fetch_native_catalog(
    url: str,
    token: str = "",
    *,
    etag: str = "",
    last_modified: str = "",
    page_size: int = 100,
    timeout: float = DEFAULT_TIMEOUT,
    max_pages: int = 100,
) -> dict:
    """读取 native 源的分页目录；返回统一目录条目与缓存元信息。"""
    page = 1
    items: list[dict] = []
    hashes: list[str] = []
    first_etag = ""
    first_last_modified = ""
    not_modified = False
    while page <= max_pages:
        query = urllib.parse.urlencode({"page": page, "page_size": int(page_size)})
        page_url = _join_native_base(url, f"v1/catalog?{query}")
        headers: dict[str, str] = {}
        if page == 1:
            if etag:
                headers["If-None-Match"] = etag
            if last_modified:
                headers["If-Modified-Since"] = last_modified
        response = http_get(page_url, token=token, headers=headers, timeout=timeout)
        if page == 1 and response["status"] == 304:
            not_modified = True
            first_etag = response["headers"].get("etag") or etag
            first_last_modified = response["headers"].get("last-modified") or last_modified
            break
        body = response["body"]
        hashes.append(hashlib.sha256(body).hexdigest())
        if page == 1:
            first_etag = response["headers"].get("etag") or ""
            first_last_modified = response["headers"].get("last-modified") or ""
        try:
            payload = json.loads(_decode_text(body))
        except ValueError as exc:
            raise AppError(CODE_BAD_REQUEST, f"native 目录不是合法 JSON：{exc}", field="repositories") from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
            raise AppError(CODE_BAD_REQUEST, "native 目录缺少 items 列表", field="repositories")
        for entry in payload["items"]:
            if not isinstance(entry, dict):
                continue
            version = str(entry.get("version") or "").strip() or "1.0"
            app_key = str(entry.get("app_key") or entry.get("name") or "").strip()
            if not app_key:
                continue
            raw_entry = str(entry.get("entry") or "").strip()
            filename = str(entry.get("filename") or "").strip()
            init_file = raw_entry or filename
            size_bytes = _to_int(entry.get("size_bytes"), 0)
            size_text = str(entry.get("size_text") or "").strip()
            if not size_text and size_bytes:
                size_text = _human_size(size_bytes)
            items.append(
                {
                    "app_key": app_key,
                    "version": version,
                    "name": str(entry.get("name") or app_key),
                    "category": str(entry.get("category") or ""),
                    "description": str(entry.get("description") or ""),
                    "init_file": init_file,
                    "item_type": _to_int(entry.get("item_type"), 0),
                    "size_text": size_text,
                    "icon": str(entry.get("icon") or ""),
                    "digest": str(entry.get("digest") or ""),
                    "extra": {
                        **_item_dates(entry),
                        "download_url": str(entry.get("download_url") or ""),
                        "filename": filename,
                        "entry": str(entry.get("entry") or ""),
                        "size_bytes": size_bytes,
                    },
                }
            )
        next_page = payload.get("next_page")
        if next_page in (None, "", 0, False):
            break
        try:
            next_number = int(next_page)
        except (TypeError, ValueError):
            break
        if next_number <= page:
            break
        page = next_number
    combined = hashlib.sha256("|".join(hashes).encode("ascii")).hexdigest() if hashes else ""
    return {
        "status": 304 if not_modified else 200,
        "not_modified": not_modified,
        "content_sha": combined,
        "etag": first_etag,
        "last_modified": first_last_modified,
        "items": items,
    }


def load_native_catalog(
    url: str,
    token: str = "",
    *,
    page_size: int = 100,
    timeout: float = DEFAULT_TIMEOUT,
) -> list[dict]:
    """便捷入口：拉取完整 native 目录并返回条目列表。"""
    return fetch_native_catalog(
        url, token, page_size=page_size, timeout=timeout
    )["items"]


def _human_size(size_bytes: int) -> str:
    value = float(max(0, int(size_bytes)))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def native_package_url(base_url: str, digest: str) -> str:
    """native 源的不可变包地址。"""
    return _join_native_base(base_url, f"v1/packages/{digest}")


# ------------------------------------------------------------- 配置文本


def parse_config_text(text: str) -> dict:
    """解析并校验粘贴的 JSON 配置（apphub-config-v1）。

    返回规范化结构：``{format, sources: [...], default_token?}``；
    非法时抛 ``AppError(CODE_CONFIG_INVALID)``，绝不半接受。
    每个源里的 ``token`` / ``write_token`` 是否出现用 ``has_*`` 标记，
    避免“没写”与“显式清空为空串”混淆。
    """
    raw_text = str(text or "").lstrip("\ufeff").strip()
    if not raw_text:
        raise AppError(CODE_CONFIG_INVALID, "配置文本为空", field="config")
    try:
        payload = json.loads(raw_text)
    except ValueError as exc:
        raise AppError(CODE_CONFIG_INVALID, f"配置不是合法 JSON：{exc}", field="config") from exc
    if not isinstance(payload, dict):
        raise AppError(CODE_CONFIG_INVALID, "配置顶层必须是对象", field="config")
    fmt = str(payload.get("format") or "apphub-config-v1").strip()
    if fmt != "apphub-config-v1":
        raise AppError(CODE_CONFIG_INVALID, f"不支持的配置格式：{fmt}", field="config")
    sources_raw = payload.get("sources")
    if not isinstance(sources_raw, list):
        raise AppError(CODE_CONFIG_INVALID, "配置缺少 sources 列表", field="config")

    sources: list[dict] = []
    seen_ids: set[str] = set()
    for index, item in enumerate(sources_raw, start=1):
        if not isinstance(item, dict):
            raise AppError(CODE_CONFIG_INVALID, f"第 {index} 个源不是对象", field="config")
        url = str(item.get("url") or "").strip()
        protocol = str(item.get("protocol") or "appbox").strip().lower()
        if protocol not in ("appbox", "native", "dingtalk"):
            raise AppError(CODE_CONFIG_INVALID, f"第 {index} 个源协议不支持：{protocol}", field="config")
        if protocol != "dingtalk" and not url:
            raise AppError(CODE_CONFIG_INVALID, f"第 {index} 个源缺少 url", field="config")
        name = str(item.get("name") or url or item.get("space_name") or item.get("space_id") or "").strip()
        source_id = str(item.get("id") or "").strip()
        if not source_id:
            source_id = _source_id_from(name or url)
        base_id = source_id
        suffix = 2
        while source_id in seen_ids:
            source_id = f"{base_id}-{suffix}"
            suffix += 1
        seen_ids.add(source_id)
        normalized = {
            "id": source_id,
            "name": name,
            "url": url,
            "protocol": protocol,
            "enabled": bool(item.get("enabled", True)),
            "is_public": bool(item.get("is_public", False)),
            "has_token": "token" in item and item.get("token") is not None,
            "token": str(item.get("token") or "") if "token" in item else "",
            "has_write_token": "write_token" in item and item.get("write_token") is not None,
            "write_token": str(item.get("write_token") or "") if "write_token" in item else "",
            "auth_id": "",
            "space_id": "",
            "space_type": "",
            "space_name": "",
            "root_folder_id": "",
            "folder_id": "",
            "folder_path": "",
            "scan_depth": 3,
        }
        if normalized["is_public"]:
            normalized.update(has_token=True, token="", has_write_token=True, write_token="")
        if protocol == "dingtalk":
            auth_id = str(item.get("auth_id") or "").strip()
            space_type = normalize_space_type(item.get("space_type"))
            if not is_known_space_type(space_type):
                raise AppError(
                    CODE_CONFIG_INVALID,
                    f"第 {index} 个钉盘源的空间类型不支持：{space_type}",
                    field="config",
                )
            is_wiki = is_wiki_space_type(space_type)
            space_id = str(item.get("space_id") or "").strip()
            root_folder_id = str(item.get("root_folder_id") or "").strip()
            folder_id = str(item.get("folder_id") or "").strip()
            if not auth_id:
                raise AppError(CODE_CONFIG_INVALID, f"第 {index} 个钉盘源缺少 auth_id", field="config")
            if is_wiki:
                # 知识库的 workspaceId 是唯一必需定位；根节点可能没有 rootFolderId，
                # 因此 folder_id / root_folder_id 都允许为空（空 = 知识库根目录）。
                if not space_id:
                    raise AppError(
                        CODE_CONFIG_INVALID,
                        f"第 {index} 个知识库源缺少 space_id（workspaceId）",
                        field="config",
                    )
                # 不用 root_folder_id 回填空 folder_id：知识库根以空 folder_id
                # 表示（刷新时不传 --folder），回填会被误当成根节点文件夹。
            else:
                if not (space_id or root_folder_id):
                    raise AppError(
                        CODE_CONFIG_INVALID,
                        f"第 {index} 个钉盘源缺少 space_id / root_folder_id",
                        field="config",
                    )
                if not (folder_id or root_folder_id):
                    raise AppError(
                        CODE_CONFIG_INVALID,
                        f"第 {index} 个钉盘源缺少 folder_id / root_folder_id",
                        field="config",
                    )
                # 旧钉盘源保留“root_folder_id 省略时用 folder_id 补齐”的兼容语义。
                root_folder_id = root_folder_id or folder_id
                folder_id = folder_id or root_folder_id
            try:
                scan_depth = int(item.get("scan_depth") or 3)
            except (TypeError, ValueError) as exc:
                raise AppError(
                    CODE_CONFIG_INVALID,
                    f"第 {index} 个钉盘源的 scan_depth 必须是 1..5 的整数",
                    field="config",
                ) from exc
            if not (1 <= scan_depth <= 5):
                raise AppError(
                    CODE_CONFIG_INVALID,
                    f"第 {index} 个钉盘源的 scan_depth 必须是 1..5 的整数",
                    field="config",
                )
            normalized.update(
                auth_id=auth_id,
                space_id=space_id,
                space_type=space_type,
                space_name=str(item.get("space_name") or "").strip(),
                root_folder_id=root_folder_id,
                folder_id=folder_id,
                folder_path=str(item.get("folder_path") or "").strip(),
                scan_depth=scan_depth,
                # 钉盘源使用隔离授权，不需要也不接受仓库令牌；不把历史令牌写回配置。
                is_public=False,
                has_token=False,
                token="",
                has_write_token=False,
                write_token="",
            )
        sources.append(normalized)

    result = {"format": "apphub-config-v1", "sources": sources}
    if "default_token" in payload and payload.get("default_token") is not None:
        result["has_default_token"] = True
        result["default_token"] = str(payload.get("default_token") or "")
    else:
        result["has_default_token"] = False
    return result


def _source_id_from(text: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", str(text or "")).strip("-._").lower()
    if cleaned:
        return cleaned[:40]
    return "source-" + hashlib.sha1(str(text).encode("utf-8")).hexdigest()[:8]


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
