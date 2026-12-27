"""钉盘仓库服务：多账号授权、隔离登录、空间/文件夹浏览与钉盘读写。

每个钉盘授权账号在 ``data/dingtalk/accounts/<account_id>/`` 下独享一套
``dws`` 配置目录与 keychain 目录；系统默认 ``~/.dws`` 不参与任何读写，
因此不会和用户本机的钉钉授权冲突。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
import time
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from apphub.application.shared.errors import (
    CODE_BAD_REQUEST,
    CODE_CONFIG_INVALID,
    CODE_INTERNAL,
    CODE_NOT_FOUND,
    CODE_REPO_AUTH,
    AppError,
)

from .appitem import collect_drive_items
from ..outbound.safe_http import open_safe_url
from .runner import (
    DwsRunner,
    _raise_if_failed,
    extract_login_url,
    kill_process_tree,
    resolve_dws_command,
)
from .space import is_wiki_space_type, normalize_space_type

_ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_STATUS_CACHE_TTL = 15.0
_LOGIN_URL_TIMEOUT = 20.0


def _harden_dir(path: Path) -> None:
    """POSIX 下把隔离目录收紧为 0700；目录里可能存放 dws 登录态，不能给其他用户读。"""
    if os.name == "nt":
        return
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    _harden_dir(path)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    staging = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    staging.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    if os.name != "nt":
        try:
            os.chmod(staging, 0o600)
        except OSError:
            pass
    last_error: OSError | None = None
    for index in range(6):
        try:
            os.replace(staging, path)
            return
        except OSError as exc:
            last_error = exc
            if index < 5:
                time.sleep(0.05 * (index + 1))
    assert last_error is not None
    raise last_error


def _read_json(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _safe_rmtree(root: Path, target: Path) -> bool:
    """只允许删除 root 内部的目录，避免路径拼错误删外部数据。"""
    try:
        resolved_root = root.resolve()
        resolved_target = target.resolve()
    except OSError:
        return False
    if resolved_target == resolved_root or resolved_root not in resolved_target.parents:
        return False
    if not resolved_target.exists():
        return True
    shutil.rmtree(resolved_target, ignore_errors=True)
    return not resolved_target.exists()


def _as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _candidate_containers(payload: dict[str, Any], *, max_depth: int = 4) -> list[dict[str, Any]]:
    """按广度优先列出信封里可能承载业务数据的字典（data/result/body 多层嵌套）。

    dws 不同子命令的输出信封不完全一致：drive 常用 ``{ok, data}``，
    wiki space/node 命令可能返回 ``{success, result}`` 或直接顶层对象。
    这里不绑定某一种形状，只要业务字段出现在任意可识别层级都能找到。
    """

    if not isinstance(payload, dict):
        return []
    seen: set[int] = set()
    ordered: list[dict[str, Any]] = [payload]
    seen.add(id(payload))
    frontier = [payload]
    for _ in range(max_depth):
        next_frontier: list[dict[str, Any]] = []
        for block in frontier:
            for key in ("result", "data", "body"):
                child = block.get(key)
                if isinstance(child, dict) and id(child) not in seen:
                    seen.add(id(child))
                    ordered.append(child)
                    next_frontier.append(child)
        frontier = next_frontier
        if not frontier:
            break
    return ordered


def _find_list_block(
    payload: dict[str, Any], keys: tuple[str, ...]
) -> tuple[dict[str, Any], str, list[Any]]:
    """在候选容器里找到第一个包含指定列表键的对象，返回 ``(容器, 键名, 列表)``。"""

    for block in _candidate_containers(payload):
        for key in keys:
            value = block.get(key)
            if isinstance(value, list):
                return block, key, value
    return payload, "", []


def _find_field(
    payload: dict[str, Any], block: dict[str, Any], keys: tuple[str, ...]
) -> Any:
    """按“列表所在容器 → 由内到外的信封层”查找字段，兼容分页字段落在父容器的形状。"""

    containers = [block]
    for container in reversed(_candidate_containers(payload)):
        if container is not block:
            containers.append(container)
    for container in containers:
        for key in keys:
            if key in container and container.get(key) is not None:
                return container.get(key)
    return None


def _normalize_list_entry(item: Any, *, wiki: bool = False) -> dict[str, Any] | None:
    """把 drive/wiki 的目录条目归一成扫描器使用的形状。

    - wiki 的 ``nodeType`` 是小写 ``folder``/``file``，统一转大写，目录判断大小写兼容；
    - wiki 上传后 ``name`` 不带扩展名，扩展名在 ``extension`` 中，这里拼成
      ``name.extension``，否则 ``.zip/.yml`` 识别会漏掉；
    - 已是完整文件名（如 ``Demo.zip`` 且 extension=zip）时不重复拼接。
    """

    if not isinstance(item, dict):
        return None
    node_id = str(
        item.get("nodeId")
        or item.get("fileId")
        or item.get("node_id")
        or item.get("dentryId")
        or ""
    ).strip()
    raw_name = str(item.get("name") or "").strip()
    if not node_id or not raw_name:
        return None
    if wiki:
        # wiki 的权威目录标记是 nodeType（小写 folder/file），优先于可能存在的其它 type 字段。
        raw_type = item.get("nodeType") or item.get("node_type") or item.get("type") or "FILE"
    else:
        raw_type = item.get("type") or item.get("nodeType") or "FILE"
    entry_type = str(raw_type).strip().upper()
    extension = str(item.get("extension") or "").strip().lstrip(".")
    name = raw_name
    if extension and entry_type != "FOLDER":
        lower_name = raw_name.lower()
        lower_ext = extension.lower()
        if lower_ext != "folder" and not lower_name.endswith(f".{lower_ext}"):
            # 不能仅凭“名字里含点”判断已有扩展名：DemoApp_1.2.3 的最后一段是版本号。
            name = f"{raw_name}.{extension}"
    return {
        "node_id": node_id,
        "name": name,
        "type": entry_type,
        "size": _as_int(item.get("fileSize") or item.get("size") or item.get("sizeBytes")),
        "dentry_id": str(item.get("dentryId") or ""),
        "extension": extension,
        "workspace_id": str(item.get("workspaceId") or item.get("spaceId") or ""),
        "parent_id": str(item.get("parentFolderId") or item.get("folderId") or ""),
        "wiki": bool(wiki),
    }


def _normalize_drive_entry(item: Any) -> dict[str, Any] | None:
    """兼容旧调用名；drive/wiki 条目共用同一套归一化规则。"""

    return _normalize_list_entry(item, wiki=False)


def _normalize_inspect_node(block: dict[str, Any]) -> dict[str, Any]:
    """归一 ``drive +inspect`` 结果：兼容小写 nodeType 与 spaceId/workspaceId/ws。"""

    info = dict(block)
    raw_type = info.get("nodeType") or info.get("node_type") or info.get("type") or ""
    if raw_type:
        # 保留服务端原字段，同时补齐大写 type，既有调用方判断 FOLDER 不受影响。
        info["type"] = str(raw_type).strip().upper()
        if not info.get("nodeType"):
            info["nodeType"] = str(raw_type).strip().lower()
    node_id = str(
        info.get("fileId")
        or info.get("nodeId")
        or info.get("dentryUuid")
        or info.get("dentryId")
        or ""
    ).strip()
    if node_id:
        if not info.get("fileId"):
            info["fileId"] = node_id
        if not info.get("nodeId"):
            info["nodeId"] = node_id
    raw_space = info.get("spaceId") or info.get("workspaceId") or info.get("ws")
    if isinstance(raw_space, dict):
        raw_space = (
            raw_space.get("workspaceId")
            or raw_space.get("spaceId")
            or raw_space.get("id")
            or ""
        )
    space_id = str(raw_space or "").strip()
    if space_id:
        info["spaceId"] = space_id
        if not info.get("workspaceId"):
            info["workspaceId"] = space_id
    return info


class DingTalkClient:
    """对 ``dws`` 命令的薄封装；测试可整体替换本类实例。"""

    def __init__(self, runner: DwsRunner) -> None:
        self._runner = runner

    @property
    def runner(self) -> DwsRunner:
        return self._runner

    def set_runner(self, runner: DwsRunner) -> None:
        self._runner = runner

    @property
    def available(self) -> bool:
        return self._runner.available

    @property
    def display_path(self) -> str:
        return self._runner.display_path

    def _env(self, account_dir: Path) -> dict[str, str]:
        return self._runner.isolated_env(account_dir)

    def auth_status(self, account_dir: Path, *, timeout: float = 40.0) -> dict[str, Any]:
        return self._runner.run_json(
            ["auth", "status"], env=self._env(account_dir), timeout=timeout
        )

    def list_spaces(self, account_dir: Path) -> list[dict[str, Any]]:
        env = self._env(account_dir)
        spaces: list[dict[str, Any]] = []
        # 同时枚举钉盘（mySpace/orgSpace）与知识库（myWikiSpace/orgWikiSpace）。
        # 知识库条目 ID 字段是 workspaceId、名称可能是 name，且根节点可能没有 rootFolderId。
        for requested_type in ("mySpace", "orgSpace", "myWikiSpace", "orgWikiSpace"):
            cursor = ""
            finished = False
            for _page in range(50):
                args = ["wiki", "space", "list", "--type", requested_type]
                if cursor:
                    args += ["--cursor", cursor]
                payload = self._runner.run_json(args, env=env, timeout=60.0)
                # 真实 dws 返回：知识库用 wikiSpaces（workspaceId/name），
                # 钉盘空间用 items/spaces；同时兼容录制/旧版本形状。
                list_keys = (
                    ("wikiSpaces", "spaces", "items")
                    if is_wiki_space_type(requested_type)
                    else ("items", "spaces", "wikiSpaces")
                )
                block, _key, items = _find_list_block(payload, list_keys)
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    space_id = str(
                        item.get("spaceId") or item.get("workspaceId") or ""
                    ).strip()
                    root_folder_id = str(
                        item.get("rootFolderId") or item.get("rootNodeId") or ""
                    ).strip()
                    if not space_id and not root_folder_id:
                        continue
                    space_type = normalize_space_type(
                        item.get("spaceType")
                        or item.get("space_type")
                        or requested_type
                    )
                    spaces.append(
                        {
                            "space_id": space_id,
                            "space_name": str(
                                item.get("spaceName")
                                or item.get("name")
                                or space_id
                                or root_folder_id
                            ).strip(),
                            "space_type": space_type,
                            "root_folder_id": root_folder_id,
                            "create_time": item.get("createTime"),
                            "modify_time": item.get("modifyTime"),
                        }
                    )
                next_token = str(
                    _find_field(
                        payload,
                        block,
                        ("nextCursor", "next_cursor", "nextToken", "next_token"),
                    )
                    or ""
                )
                has_more = _find_field(payload, block, ("hasMore",))
                if next_token and str(next_token) != cursor:
                    cursor = str(next_token)
                    continue
                if has_more is True:
                    # hasMore=true 但游标没前进：继续请求只会原地打转，显式失败避免静默漏空间。
                    raise AppError(
                        CODE_BAD_REQUEST,
                        f"钉盘/知识库空间列表分页未前进（{requested_type}）",
                        field="dingtalk",
                    )
                finished = True
                break
            if not finished:
                raise AppError(
                    CODE_BAD_REQUEST,
                    f"钉盘/知识库空间列表分页超过上限（{requested_type}），未完整读取",
                    field="dingtalk",
                )
        return spaces

    def inspect_node(self, account_dir: Path, node_id: str) -> dict[str, Any]:
        payload = self._runner.run_json(
            ["drive", "+inspect", "--node", str(node_id)],
            env=self._env(account_dir),
            timeout=60.0,
        )
        containers = _candidate_containers(payload)
        for block in containers:
            if isinstance(block.get("file"), dict):
                return _normalize_inspect_node(block["file"])
        # 没包在 file 里时，先找带节点身份/明确 nodeType 的对象（兼容 wiki 小写）。
        for block in containers:
            if any(block.get(key) for key in ("fileId", "nodeId", "dentryUuid", "nodeType")):
                return _normalize_inspect_node(block)
        # 最后才回退到只有 type 字段的形状，避免误把信封外层字段当节点。
        for block in containers:
            if any(block.get(key) for key in ("type", "spaceId", "workspaceId", "ws")):
                return _normalize_inspect_node(block)
        return {}

    def list_folder(
        self,
        account_dir: Path,
        folder_id: str,
        *,
        limit: int = 50,
        max_pages: int = 80,
        max_items: int = 4000,
    ) -> dict[str, Any]:
        """翻页列目录（单页上限 50）；遇到 dws 严格分页未证明时保留已读数据并标 truncated。"""
        env = self._env(account_dir)
        cursor = ""
        files: list[dict[str, Any]] = []
        truncated = False
        pages = 0
        while True:
            if pages >= max_pages:
                truncated = True
                break
            pages += 1
            args = [
                "drive",
                "+list",
                "--folder",
                str(folder_id),
                "--limit",
                str(max(1, min(50, int(limit)))),
            ]
            if cursor:
                args += ["--cursor", cursor]
            returncode, payload, raw = self._runner.run_raw_json(
                args, env=env, timeout=60.0
            )
            if payload is None:
                raise AppError(
                    CODE_BAD_REQUEST,
                    f"读取钉盘目录失败：{raw or f'退出码 {returncode}'}",
                    field="dingtalk",
                )
            error_raw = payload.get("error")
            error_block = error_raw if isinstance(error_raw, dict) else {}
            ok_flag = payload.get("ok")
            if ok_flag is None:
                ok_flag = payload.get("success", True)
            failed = bool(ok_flag is False or error_block or (isinstance(error_raw, str) and error_raw))
            if failed:
                error_block = payload.get("error") if isinstance(payload.get("error"), dict) else {}
                details = error_block.get("details") if isinstance(error_block.get("details"), dict) else {}
                partial = details.get("files") if isinstance(details.get("files"), list) else []
                for item in partial:
                    normalized = _normalize_drive_entry(item)
                    if normalized is not None:
                        files.append(normalized)
                subtype = str(error_block.get("subtype") or "")
                if (
                    partial
                    and details.get("complete") is False
                    and (
                        "pagination" in subtype
                        or str(details.get("status") or "") == "partial_success"
                    )
                ):
                    truncated = True
                    break
                _raise_if_failed(payload, returncode or 1)
            data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
            raw_files = data.get("files")
            if not isinstance(raw_files, list):
                raise AppError(
                    CODE_BAD_REQUEST,
                    f"读取钉盘目录失败：响应缺少 files 列表（{folder_id}）",
                    field="dingtalk",
                )
            for item in raw_files:
                normalized = _normalize_drive_entry(item)
                if normalized is not None:
                    files.append(normalized)
            if len(files) >= max_items:
                truncated = True
                break
            next_cursor = str(data.get("nextCursor") or data.get("next_cursor") or "")
            has_more = bool(data.get("hasMore"))
            if not has_more:
                break
            if not next_cursor or next_cursor == cursor:
                truncated = True
                break
            cursor = next_cursor
        return {"files": files, "truncated": truncated, "pages": pages}

    def list_wiki_folder(
        self,
        account_dir: Path,
        workspace_id: str,
        folder_id: str = "",
        *,
        limit: int = 50,
        max_pages: int = 80,
        max_items: int = 4000,
    ) -> dict[str, Any]:
        """列出知识库节点（``dws wiki node list``）。

        ``folder_id`` 为空时不传 ``--folder``，表示列知识库根目录；
        分页每页最多 50 条，游标使用 ``--cursor``。
        """

        workspace = str(workspace_id or "").strip()
        if not workspace:
            raise AppError(CODE_BAD_REQUEST, "缺少知识库空间 ID", field="workspace_id")
        env = self._env(account_dir)
        parent_id = str(folder_id or "").strip()
        cursor = ""
        files: list[dict[str, Any]] = []
        truncated = False
        pages = 0
        while True:
            if pages >= max_pages:
                truncated = True
                break
            pages += 1
            args = [
                "wiki",
                "node",
                "list",
                "--workspace",
                workspace,
            ]
            if parent_id:
                args += ["--folder", parent_id]
            args += ["--limit", str(max(1, min(50, int(limit))))]
            if cursor:
                args += ["--cursor", cursor]
            returncode, payload, raw = self._runner.run_raw_json(
                args, env=env, timeout=60.0
            )
            if payload is None:
                raise AppError(
                    CODE_BAD_REQUEST,
                    f"读取知识库目录失败：{raw or f'退出码 {returncode}'}",
                    field="dingtalk",
                )
            error_raw = payload.get("error")
            error_block = error_raw if isinstance(error_raw, dict) else {}
            ok_flag = payload.get("ok")
            if ok_flag is None:
                ok_flag = payload.get("success", True)
            failed = bool(
                ok_flag is False
                or error_block
                or (isinstance(error_raw, str) and error_raw)
            )
            if failed:
                details = (
                    error_block.get("details")
                    if isinstance(error_block.get("details"), dict)
                    else {}
                )
                partial: list[Any] = []
                for key in ("nodes", "items", "files"):
                    if isinstance(details.get(key), list):
                        partial = details[key]
                        break
                for item in partial:
                    normalized = _normalize_list_entry(item, wiki=True)
                    if normalized is not None:
                        files.append(normalized)
                subtype = str(error_block.get("subtype") or "")
                if (
                    partial
                    and details.get("complete") is False
                    and (
                        "pagination" in subtype
                        or str(details.get("status") or "") == "partial_success"
                    )
                ):
                    truncated = True
                    break
                _raise_if_failed(payload, returncode or 1)

            block, _key, raw_nodes = _find_list_block(payload, ("nodes", "items", "files"))
            if not raw_nodes and not any(
                isinstance(block.get(key), list) for key in ("nodes", "items", "files")
            ):
                raise AppError(
                    CODE_BAD_REQUEST,
                    f"读取知识库目录失败：响应缺少 nodes 列表（{parent_id or '根目录'}）",
                    field="dingtalk",
                )
            for item in raw_nodes:
                normalized = _normalize_list_entry(item, wiki=True)
                if normalized is not None:
                    files.append(normalized)
            if len(files) >= max_items:
                truncated = True
                break

            next_cursor = str(
                _find_field(
                    payload,
                    block,
                    ("nextCursor", "next_cursor", "nextToken", "next_token"),
                )
                or ""
            )
            has_more = _find_field(payload, block, ("hasMore",))
            auto_complete = _find_field(payload, block, ("autoPageComplete",))
            if has_more is False or auto_complete is True:
                break
            if not next_cursor:
                if has_more is True:
                    truncated = True
                break
            if next_cursor == cursor:
                truncated = True
                break
            cursor = next_cursor
        return {"files": files, "truncated": truncated, "pages": pages}

    def download_url(self, account_dir: Path, node_id: str) -> dict[str, Any]:
        payload = self._runner.run_json(
            ["drive", "download", "--node", str(node_id), "--url-only"],
            env=self._env(account_dir),
            timeout=60.0,
        )
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        url = str(payload.get("downloadUrl") or data.get("downloadUrl") or "").strip()
        if not url:
            raise AppError(CODE_BAD_REQUEST, f"钉盘未返回下载地址：{node_id}", field="dingtalk")
        headers = payload.get("headers") or data.get("headers") or {}
        return {
            "url": url,
            "headers": {str(k): str(v) for k, v in headers.items()} if isinstance(headers, dict) else {},
            "file_name": str(payload.get("fileName") or data.get("fileName") or ""),
            "file_size": int(payload.get("fileSize") or data.get("fileSize") or 0),
        }

    def download_text(self, account_dir: Path, node_id: str, *, max_bytes: int = 512 * 1024) -> str:
        info = self.download_url(account_dir, node_id)
        url = info["url"]
        if not url.lower().startswith(("http://", "https://")):
            raise AppError(CODE_BAD_REQUEST, "钉盘下载地址不是 HTTP(S)，已拒绝读取", field="dingtalk")
        request = urllib.request.Request(url, headers=info.get("headers") or {}, method="GET")
        try:
            with open_safe_url(request, timeout=30) as response:
                data = response.read(max_bytes + 1)
        except Exception as exc:  # noqa: BLE001
            raise AppError(CODE_BAD_REQUEST, f"读取钉盘 yml 失败：{exc}", field="dingtalk") from exc
        if len(data) > max_bytes:
            raise AppError(CODE_BAD_REQUEST, "钉盘 yml 超过大小上限，已拒绝读取", field="dingtalk")
        try:
            return data.decode("utf-8-sig")
        except UnicodeDecodeError:
            return data.decode("gb18030", "replace")

    def upload_file(
        self,
        account_dir: Path,
        local_path: Path,
        *,
        folder_id: str = "",
        space_id: str = "",
        remote_name: str = "",
        overwrite_node_id: str = "",
        space_type: str = "",
        timeout: float = 900.0,
    ) -> dict[str, Any]:
        """上传工作目录内的普通文件；本地文件名会用作相对 --file 参数。

        知识库（wiki）必须走 ``--workspace <workspaceId>``（不能只传 ``--space-id``）；
        覆盖已有节点时使用 ``--node <nodeId> --workspace <workspaceId>``。
        """
        source = Path(local_path)
        if not source.is_file():
            raise AppError(CODE_BAD_REQUEST, f"待上传文件不存在：{source}", field="dingtalk")
        is_wiki = is_wiki_space_type(space_type)
        workspace = str(space_id or "").strip()
        if is_wiki and not workspace:
            raise AppError(CODE_BAD_REQUEST, "知识库上传缺少 workspaceId", field="workspace_id")
        args = ["drive", "+upload", "--file", source.name, "--yes"]
        if remote_name:
            args += ["--file-name", str(remote_name)]
        if is_wiki:
            if overwrite_node_id:
                args += ["--node", str(overwrite_node_id)]
            elif folder_id:
                args += ["--folder", str(folder_id)]
            args += ["--workspace", workspace]
        else:
            if overwrite_node_id:
                args += ["--node", str(overwrite_node_id)]
            elif folder_id:
                args += ["--folder", str(folder_id)]
                if space_id:
                    args += ["--space-id", str(space_id)]
            elif space_id:
                args += ["--space-id", str(space_id)]
        payload = self._runner.run_json(
            args,
            env=self._env(account_dir),
            cwd=source.parent,
            timeout=timeout,
        )
        result = _extract_node_result(payload, fallback_name=remote_name or source.name)
        if is_wiki:
            result["space_type"] = normalize_space_type(space_type)
            result["space_id"] = workspace
        return result

    def create_folder(
        self,
        account_dir: Path,
        name: str,
        *,
        folder_id: str = "",
        space_id: str = "",
        space_type: str = "",
    ) -> dict[str, Any]:
        if is_wiki_space_type(space_type):
            workspace = str(space_id or "").strip()
            if not workspace:
                raise AppError(
                    CODE_BAD_REQUEST, "创建知识库目录缺少 workspaceId", field="workspace_id"
                )
            args = [
                "wiki",
                "node",
                "create",
                "--workspace",
                workspace,
                "--name",
                str(name),
                "--type",
                "folder",
            ]
            if folder_id:
                args += ["--folder", str(folder_id)]
        else:
            args = ["drive", "+create-folder", "--name", str(name)]
            if folder_id:
                args += ["--folder", str(folder_id)]
            if space_id:
                args += ["--space-id", str(space_id)]
        payload = self._runner.run_json(
            args, env=self._env(account_dir), timeout=60.0
        )
        return _extract_node_result(payload, fallback_name=str(name))

    def delete_node(
        self,
        account_dir: Path,
        node_id: str,
        *,
        space_id: str = "",
        space_type: str = "",
    ) -> dict[str, Any]:
        if is_wiki_space_type(space_type):
            workspace = str(space_id or "").strip()
            if not workspace:
                raise AppError(
                    CODE_BAD_REQUEST, "删除知识库节点缺少 workspaceId", field="workspace_id"
                )
            args = [
                "wiki",
                "node",
                "delete",
                "--workspace",
                workspace,
                "--node",
                str(node_id),
                "--yes",
            ]
        else:
            args = ["drive", "+delete", "--node", str(node_id), "--yes"]
        payload = self._runner.run_json(
            args,
            env=self._env(account_dir),
            timeout=60.0,
        )
        return payload

    def logout(self, account_dir: Path) -> None:
        """清除该隔离运行目录对应的本地登录态（不会影响系统默认 ~/.dws）。"""
        self._runner.run_json(
            ["auth", "logout", "--yes"],
            env=self._env(account_dir),
            timeout=40.0,
        )


def _extract_node_result(payload: dict[str, Any], *, fallback_name: str = "") -> dict[str, Any]:
    """从 ``+upload`` / ``+create-folder`` 的回执里尽量提取稳定节点信息。"""
    candidates: list[dict[str, Any]] = []
    for block in _candidate_containers(payload):
        for key in ("file", "folder", "node", "item"):
            value = block.get(key)
            if isinstance(value, dict):
                candidates.append(value)
        candidates.append(block)
    node_id = ""
    name = ""
    size = 0
    for block in candidates:
        node_id = str(
            block.get("fileId")
            or block.get("nodeId")
            or block.get("dentryUuid")
            or block.get("dentryId")
            or ""
        ).strip()
        name = str(block.get("name") or "").strip()
        size = _as_int(block.get("size") or block.get("fileSize") or block.get("sizeBytes"))
        if node_id:
            break
    workspace_id = ""
    for block in candidates:
        workspace_id = str(
            block.get("workspaceId") or block.get("spaceId") or ""
        ).strip()
        if workspace_id:
            break
    return {
        "node_id": node_id,
        "name": name or fallback_name,
        "size": size,
        "workspace_id": workspace_id,
        "raw": payload,
    }


class DingTalkService:
    """钉钉授权账号与操作的门面。"""

    def __init__(
        self,
        data_root: Path,
        *,
        runner: DwsRunner | None = None,
        client: DingTalkClient | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._root = Path(data_root) / "dingtalk"
        _ensure_private_dir(self._root)
        self._settings_path = self._root / "settings.json"
        self._accounts_root = self._root / "accounts"
        # 隔离运行目录：DWS_CONFIG_DIR / DWS_KEYCHAIN_DIR 都放在这里。
        # 关键约束：这个目录创建后**不能移动/改名**——dws 在 Windows 上按
        # DWS_KEYCHAIN_DIR 路径派生注册表命名空间（dir-<hash>），换路径会读不到凭据。
        self._slots_root = self._root / "slots"
        _ensure_private_dir(self._accounts_root)
        _ensure_private_dir(self._slots_root)
        self._clock = clock
        self._lock = threading.RLock()
        self._runner = runner
        if client is not None:
            # 测试注入的假客户端：只用于替换 dws 交互，不改变账号/目录行为。
            self._client: DingTalkClient = client
        else:
            self._client = DingTalkClient(self._resolve_runner_locked())
        self._sessions: dict[str, dict[str, Any]] = {}
        self._status_cache: dict[str, tuple[float, dict[str, Any]]] = {}

    # ------------------------------------------------------------- 设置 / dws 探测

    def _saved_settings(self) -> dict[str, Any]:
        return _read_json(self._settings_path)

    def _resolve_runner_locked(self) -> DwsRunner:
        saved = self._saved_settings()
        explicit = str(saved.get("dws_path") or "").strip()
        runner = self._runner if self._runner is not None else DwsRunner(explicit)
        self._runner = runner
        return runner

    def _refresh_runner_locked(self) -> None:
        saved = self._saved_settings()
        explicit = str(saved.get("dws_path") or "").strip()
        runner = DwsRunner(explicit)
        self._runner = runner
        if isinstance(self._client, DingTalkClient):
            self._client.set_runner(runner)

    @property
    def client(self) -> DingTalkClient:
        with self._lock:
            return self._client

    def settings(self) -> dict[str, Any]:
        saved = self._saved_settings()
        client = self._client
        available = bool(client and client.available)
        return {
            "dws_path": str(saved.get("dws_path") or ""),
            "dws_available": available,
            "dws_resolved_path": client.display_path if available and client else "",
            "dws_error": "" if available else "未检测到钉钉 dws CLI；请先安装 dws 或填写可执行文件路径",
        }

    def update_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise AppError(CODE_BAD_REQUEST, "设置必须是对象", field="dingtalk")
        if "dws_path" in payload and payload.get("dws_path") is not None:
            value = str(payload.get("dws_path") or "").strip()
            if value and resolve_dws_command(value) is None:
                raise AppError(
                    CODE_CONFIG_INVALID,
                    f"指定的 dws 路径不可用：{value}",
                    field="dws_path",
                )
            saved = self._saved_settings()
            saved["dws_path"] = value
            _atomic_write_json(self._settings_path, saved)
            with self._lock:
                self._refresh_runner_locked()
                self._status_cache.clear()
        return self.settings()

    def _require_available(self) -> None:
        if not self._client or not self._client.available:
            raise AppError(
                CODE_BAD_REQUEST,
                "未检测到钉钉 dws CLI；请先安装 dws，或在钉钉授权设置中填写 dws 路径",
                field="dws",
            )

    def _require_client(self) -> DingTalkClient:
        self._require_available()
        return self.client

    # ------------------------------------------------------------- 账号存储

    def _account_dir(self, account_id: str) -> Path:
        ident = str(account_id or "").strip()
        if not ident or not _ACCOUNT_ID_RE.match(ident):
            raise AppError(CODE_BAD_REQUEST, "钉钉授权账号 ID 非法", field="account_id")
        return self._accounts_root / ident

    def get_account_meta(self, account_id: str) -> dict[str, Any]:
        ident = str(account_id or "").strip()
        if not ident or not _ACCOUNT_ID_RE.match(ident):
            raise AppError(CODE_NOT_FOUND, f"钉钉授权不存在：{account_id}", field="account_id")
        meta = _read_json(self._account_dir(ident) / "meta.json")
        if not meta:
            raise AppError(CODE_NOT_FOUND, f"钉钉授权不存在：{account_id}", field="account_id")
        return self._normalize_meta(ident, meta)

    def account_dir(self, account_id: str) -> Path:
        self.get_account_meta(account_id)
        return self._account_dir(account_id)

    def _runtime_dir_for_meta(self, meta: dict[str, Any]) -> Path:
        """返回某账号的隔离运行目录（含 dws/keychain 子目录）。

        新账号指向 ``data/dingtalk/slots/<slot>/``；没有 runtime_dir 的旧记录回退到
        ``accounts/<id>/``（兼容早期目录布局）。
        """
        rel = str(meta.get("runtime_dir") or "").strip()
        if not rel:
            return self._account_dir(str(meta["id"]))
        root = self._root.resolve()
        candidate = (self._root / rel).resolve()
        if candidate == root or root not in candidate.parents:
            raise AppError(CODE_INTERNAL, f"钉钉授权运行目录非法：{rel}", field="account_id")
        return candidate

    @staticmethod
    def _normalize_meta(account_id: str, meta: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": account_id,
            "corp_id": str(meta.get("corp_id") or ""),
            "corp_name": str(meta.get("corp_name") or ""),
            "user_id": str(meta.get("user_id") or ""),
            "user_name": str(meta.get("user_name") or ""),
            "client_id": str(meta.get("client_id") or ""),
            "status": str(meta.get("status") or "active"),
            "last_error": str(meta.get("last_error") or ""),
            "last_checked_at": meta.get("last_checked_at"),
            "created_at": float(meta.get("created_at") or 0.0),
            "updated_at": float(meta.get("updated_at") or 0.0),
            "runtime_dir": str(meta.get("runtime_dir") or "").strip(),
            "retired_runtime_dirs": [
                str(item).strip()
                for item in (meta.get("retired_runtime_dirs") or [])
                if str(item).strip()
            ]
            if isinstance(meta.get("retired_runtime_dirs"), list)
            else [],
        }

    def _save_account_meta(self, account_id: str, meta: dict[str, Any]) -> dict[str, Any]:
        directory = self._account_dir(account_id)
        _ensure_private_dir(directory)
        payload = self._normalize_meta(account_id, meta)
        _atomic_write_json(directory / "meta.json", payload)
        return payload

    def list_accounts(self, *, check: bool = True) -> list[dict[str, Any]]:
        if not self._accounts_root.is_dir():
            return []
        metas: list[dict[str, Any]] = []
        for child in sorted(self._accounts_root.iterdir(), key=lambda p: p.name):
            if not child.is_dir() or not _ACCOUNT_ID_RE.match(child.name):
                continue
            meta = _read_json(child / "meta.json")
            if not meta:
                continue
            metas.append(self._normalize_meta(child.name, meta))
        metas.sort(key=lambda item: (float(item.get("created_at") or 0.0), item["id"]))
        if check and self._client is not None and self._client.available:
            for meta in metas:
                self._check_account_meta(meta)
        return metas

    def _check_account_meta(self, meta: dict[str, Any]) -> dict[str, Any]:
        """刷新单个账号的登录态（带短缓存，避免每次列表都启动 dws）。"""
        account_id = str(meta["id"])
        now = self._clock()
        cached = self._status_cache.get(account_id)
        if cached and now - cached[0] < _STATUS_CACHE_TTL:
            return cached[1]
        try:
            status = self.client.auth_status(self._runtime_dir_for_meta(meta))
        except AppError as exc:
            meta["status"] = "error"
            meta["last_error"] = exc.message
            meta["last_checked_at"] = now
            self._status_cache[account_id] = (now, dict(meta))
            return meta
        authenticated = bool(status.get("authenticated")) and bool(status.get("token_valid", True))
        if authenticated:
            meta["status"] = "active"
            meta["last_error"] = ""
            for src, dst in (
                ("corp_id", "corp_id"),
                ("corp_name", "corp_name"),
                ("user_id", "user_id"),
                ("user_name", "user_name"),
                ("client_id", "client_id"),
            ):
                if status.get(src):
                    meta[dst] = str(status.get(src))
        else:
            meta["status"] = "expired"
            meta["last_error"] = str(status.get("message") or "钉钉授权已失效，请重新授权")
        meta["last_checked_at"] = now
        meta["updated_at"] = now
        try:
            self._save_account_meta(account_id, meta)
        except OSError:
            pass
        self._status_cache[account_id] = (now, dict(meta))
        return meta

    def _discard_runtime_dir(self, runtime_dir: Path, *, root: Path) -> None:
        """清理隔离运行目录：先尽力用 dws 清掉该命名空间的本地凭据，再删目录。"""
        target = Path(runtime_dir)
        if target.exists():
            logout = getattr(self._client, "logout", None)
            if callable(logout):
                try:
                    logout(target)
                except Exception:  # noqa: BLE001 - 清理凭据失败不阻塞目录清理
                    pass
        _safe_rmtree(root, target)

    # ------------------------------------------------------------- 登录流程

    def start_login(self, *, target_account_id: str = "") -> dict[str, Any]:
        self._require_available()
        session_id = uuid.uuid4().hex[:12]
        # 与 _runtime_dir_for_meta 保持同一套真实路径：实例 home 的 data/dingtalk
        # 可能是 junction/软链（多实例共享隔离授权），dws 在 Windows 上按
        # DWS_KEYCHAIN_DIR 的绝对路径派生注册表命名空间；登录时若用未 resolve
        # 的 junction 路径，凭据会写进另一命名空间，随后读取（resolve 后）读不到。
        slot_dir = (self._slots_root / session_id).resolve()
        _ensure_private_dir(slot_dir)
        runner = self._runner or getattr(self._client, "runner", None)
        if runner is None:
            raise AppError(
                CODE_BAD_REQUEST,
                "未检测到钉钉 dws CLI；无法启动授权登录",
                field="dws",
            )
        env = runner.isolated_env(slot_dir)
        proc = runner.spawn(
            ["auth", "login", "--recommend", "--no-browser"],
            env=env,
            cwd=slot_dir,
        )
        session: dict[str, Any] = {
            "id": session_id,
            "status": "starting",
            "auth_url": "",
            "error": "",
            "account_id": "",
            "target_account_id": str(target_account_id or "").strip(),
            "slot_dir": slot_dir,
            "env": env,
            "process": proc,
            "output": [],
            "started_at": self._clock(),
            "lock": threading.Lock(),
            "url_event": threading.Event(),
        }
        with self._lock:
            self._sessions[session_id] = session
        threading.Thread(
            target=self._read_login_output,
            args=(session,),
            name=f"dingtalk-login-read-{session_id}",
            daemon=True,
        ).start()
        threading.Thread(
            target=self._wait_login_exit,
            args=(session,),
            name=f"dingtalk-login-wait-{session_id}",
            daemon=True,
        ).start()
        session["url_event"].wait(timeout=6.0)
        return self._session_view(session)

    def _read_login_output(self, session: dict[str, Any]) -> None:
        proc = session["process"]
        stream = getattr(proc, "stdout", None)
        if stream is None:
            return
        try:
            for line in stream:
                text = str(line or "")
                with session["lock"]:
                    session["output"].append(text[-500:])
                    if len(session["output"]) > 80:
                        session["output"] = session["output"][-80:]
                    if not session["auth_url"]:
                        url = extract_login_url(text)
                        if url:
                            session["auth_url"] = url
                            if session["status"] == "starting":
                                session["status"] = "pending"
                            session["url_event"].set()
        except Exception:  # noqa: BLE001 - 读流结束/中断不影响进程等待
            pass

    def _wait_login_exit(self, session: dict[str, Any]) -> None:
        proc = session["process"]
        slot_dir: Path = session["slot_dir"]
        try:
            exit_code = proc.wait(timeout=600)
        except Exception:  # noqa: BLE001 - 超时或中断
            kill_process_tree(proc)
            exit_code = -1
        session["url_event"].set()
        with session["lock"]:
            if session["status"] == "canceled":
                return
        if exit_code != 0:
            with session["lock"]:
                if session["status"] == "canceled":
                    return
                session["status"] = "failed"
                session["error"] = "钉钉授权未完成或已取消"
            self._discard_runtime_dir(slot_dir, root=self._slots_root)
            return
        try:
            status = self.client.auth_status(slot_dir)
        except AppError as exc:
            with session["lock"]:
                if session["status"] == "canceled":
                    return
                session["status"] = "failed"
                session["error"] = exc.message
            self._discard_runtime_dir(slot_dir, root=self._slots_root)
            return
        if not status.get("authenticated"):
            with session["lock"]:
                if session["status"] == "canceled":
                    return
                session["status"] = "failed"
                session["error"] = str(status.get("message") or "授权未完成")
            self._discard_runtime_dir(slot_dir, root=self._slots_root)
            return
        # 从落盘开始持会话锁：取消要么在落盘前生效（这里看到 canceled 直接退出），
        # 要么等落盘完成后看到 success，不会再出现“取消后又变成成功/半成品账号”。
        failed = False
        with session["lock"]:
            if session["status"] == "canceled":
                _safe_rmtree(self._slots_root, slot_dir)
                return
            try:
                account = self._finalize_login(session, status, slot_dir)
            except Exception as exc:  # noqa: BLE001
                session["status"] = "failed"
                session["error"] = f"保存钉钉授权失败：{exc}"
                failed = True
            else:
                session["status"] = "success"
                session["account_id"] = account["id"]
                session["account"] = account
                session["error"] = ""
        if failed:
            self._discard_runtime_dir(slot_dir, root=self._slots_root)

    def _finalize_login(
        self,
        session: dict[str, Any],
        status: dict[str, Any],
        slot_dir: Path,
    ) -> dict[str, Any]:
        corp_id = str(status.get("corp_id") or "").strip()
        user_id = str(status.get("user_id") or "").strip()
        target = str(session.get("target_account_id") or "").strip()
        if target and not _ACCOUNT_ID_RE.match(target):
            raise AppError(
                CODE_BAD_REQUEST,
                f"重新授权的目标账号 ID 非法：{target}",
                field="account_id",
            )
        if target:
            old_meta = _read_json(self._account_dir(target) / "meta.json")
            old_corp = str(old_meta.get("corp_id") or "").strip()
            old_user = str(old_meta.get("user_id") or "").strip()
            if (old_corp or old_user) and (old_corp != corp_id or old_user != user_id):
                raise AppError(
                    CODE_BAD_REQUEST,
                    "重新授权的钉钉账号与原授权不一致，已拒绝覆盖原授权",
                    field="account_id",
                )
            account_id = target
        elif corp_id and user_id:
            digest = hashlib.sha256(f"{corp_id}:{user_id}".encode("utf-8")).hexdigest()[:12]
            account_id = f"dd-{digest}"
        else:
            account_id = f"dd-{uuid.uuid4().hex[:12]}"
        target_dir = self._account_dir(account_id)
        existing = _read_json(target_dir / "meta.json") if target_dir.exists() else {}
        now = self._clock()
        # 运行目录（DWS_CONFIG_DIR/DWS_KEYCHAIN_DIR 的父目录）原地保留，不搬移；
        # 只把账号元数据原子换到新 slot 上，旧 slot 记入 retired 待删除账号时一并清理。
        root_resolved = self._root.resolve()
        slot_resolved = slot_dir.resolve()
        if slot_resolved == root_resolved or root_resolved not in slot_resolved.parents:
            raise AppError(CODE_INTERNAL, "钉钉授权运行目录越界", field="account_id")
        runtime_rel = slot_resolved.relative_to(root_resolved).as_posix()
        retired = list(existing.get("retired_runtime_dirs") or []) if isinstance(existing.get("retired_runtime_dirs"), list) else []
        old_runtime_rel = str(existing.get("runtime_dir") or "").strip()
        if old_runtime_rel and old_runtime_rel != runtime_rel:
            retired.append(old_runtime_rel)
        retired = sorted({str(item).strip() for item in retired if str(item).strip()} - {runtime_rel})
        meta = {
            "id": account_id,
            "corp_id": corp_id,
            "corp_name": str(status.get("corp_name") or ""),
            "user_id": user_id,
            "user_name": str(status.get("user_name") or ""),
            "client_id": str(status.get("client_id") or ""),
            "status": "active",
            "last_error": "",
            "last_checked_at": now,
            "created_at": float(existing.get("created_at") or now),
            "updated_at": now,
            "runtime_dir": runtime_rel,
            "retired_runtime_dirs": retired,
        }
        normalized = self._normalize_meta(account_id, meta)
        # 先在同卷 staging 目录准备新元数据，再原子换入；任何一步失败都保留旧账号。
        staging = self._accounts_root / f".staging-{account_id}-{uuid.uuid4().hex[:8]}"
        staging.mkdir(parents=True, exist_ok=False)
        _harden_dir(staging)
        backup: Path | None = None
        try:
            _atomic_write_json(staging / "meta.json", normalized)
            with self._lock:
                if target_dir.exists():
                    backup = self._accounts_root / f".backup-{account_id}-{uuid.uuid4().hex[:8]}"
                    os.replace(target_dir, backup)
                try:
                    os.replace(staging, target_dir)
                except Exception:
                    # 换入失败：把旧目录原样恢复，避免留下半成品授权。
                    if backup is not None and backup.exists() and not target_dir.exists():
                        try:
                            os.replace(backup, target_dir)
                        except OSError:
                            pass
                    raise
                self._status_cache[account_id] = (now, dict(normalized))
                if backup is not None:
                    _safe_rmtree(self._accounts_root, backup)
            if old_runtime_rel and old_runtime_rel != runtime_rel:
                old_runtime_path = (self._root / old_runtime_rel).resolve()
                root_resolved = self._root.resolve()
                if old_runtime_path != root_resolved and root_resolved in old_runtime_path.parents:
                    # 重新授权成功后才清理旧 slot 的凭据；任何中途失败都不会走到这里。
                    self._discard_runtime_dir(old_runtime_path, root=self._root)
            return normalized
        finally:
            if staging.exists():
                _safe_rmtree(self._accounts_root, staging)

    def login_status(self, session_id: str) -> dict[str, Any]:
        ident = str(session_id or "").strip()
        with self._lock:
            session = self._sessions.get(ident)
        if session is None:
            raise AppError(CODE_NOT_FOUND, "钉钉授权会话不存在或已结束", field="session_id")
        return self._session_view(session)

    def cancel_login(self, session_id: str) -> dict[str, Any]:
        ident = str(session_id or "").strip()
        with self._lock:
            session = self._sessions.get(ident)
        if session is None:
            raise AppError(CODE_NOT_FOUND, "钉钉授权会话不存在或已结束", field="session_id")
        canceled_now = False
        with session["lock"]:
            if session["status"] in ("pending", "starting"):
                session["status"] = "canceled"
                session["error"] = ""
                canceled_now = True
        if canceled_now:
            kill_process_tree(session.get("process"))
            _safe_rmtree(self._slots_root, session["slot_dir"])
        return self._session_view(session)

    @staticmethod
    def _session_view(session: dict[str, Any]) -> dict[str, Any]:
        with session["lock"]:
            view = {
                "session_id": session["id"],
                "status": session["status"],
                "auth_url": session["auth_url"],
                "error": session["error"],
                "account_id": session["account_id"],
            }
            if session.get("account"):
                view["account"] = session["account"]
            return view

    def delete_account(self, account_id: str) -> dict[str, Any]:
        meta = self.get_account_meta(account_id)
        directory = self._account_dir(meta["id"])
        runtime_paths: list[Path] = []
        try:
            current_runtime = self._runtime_dir_for_meta(meta)
            if current_runtime.resolve() != directory.resolve():
                runtime_paths.append(current_runtime)
        except AppError:
            pass
        for rel in meta.get("retired_runtime_dirs") or []:
            candidate = (self._root / str(rel)).resolve()
            root = self._root.resolve()
            if candidate != root and root in candidate.parents:
                runtime_paths.append(candidate)
        with self._lock:
            pending = [
                session["id"]
                for session in self._sessions.values()
                if session.get("target_account_id") == meta["id"]
                and session.get("status") in ("starting", "pending")
            ]
        for session_id in pending:
            try:
                self.cancel_login(session_id)
            except AppError:
                pass
        with self._lock:
            if not _safe_rmtree(self._accounts_root, directory):
                raise AppError(CODE_INTERNAL, f"删除钉钉授权目录失败：{meta['id']}", field="account_id")
            for runtime_path in runtime_paths:
                self._discard_runtime_dir(runtime_path, root=self._root)
            self._status_cache.pop(meta["id"], None)
        return {"deleted": True, "id": meta["id"]}

    # ------------------------------------------------------------- 空间 / 文件夹 / 读写

    def list_spaces(self, account_id: str, *, probe: bool = True) -> dict[str, Any]:
        meta = self.get_account_meta(account_id)
        directory = self._runtime_dir_for_meta(meta)
        client = self._require_client()
        # 先刷新一次登录态（必要时自动 refresh token），再并发探测各空间根目录可读性。
        checked = self._check_account_meta(meta)
        if checked.get("status") != "active":
            raise AppError(
                CODE_REPO_AUTH,
                checked.get("last_error") or "钉钉授权已失效，请重新授权",
                field="account_id",
            )
        spaces = client.list_spaces(directory)
        if not probe:
            return {"account_id": meta["id"], "spaces": spaces, "warnings": []}

        def probe_space(space: dict[str, Any]) -> dict[str, Any]:
            if is_wiki_space_type(space.get("space_type")):
                # 知识库根节点可能没有 rootFolderId：直接列库根（不传 --folder）
                # 就能同时验证授权与空间可读性，空知识库也合法。
                space_id = str(space.get("space_id") or "").strip()
                if not space_id:
                    return {**space, "readable": False, "error": "知识库空间缺少 workspaceId"}
                try:
                    client.list_wiki_folder(
                        directory,
                        space_id,
                        "",
                        limit=1,
                        max_pages=1,
                        max_items=1,
                    )
                    return {**space, "readable": True, "error": ""}
                except AppError as exc:
                    return {**space, "readable": False, "error": exc.message}
            root_id = str(space.get("root_folder_id") or "")
            if not root_id:
                return {**space, "readable": False, "error": "空间缺少根目录 ID"}
            try:
                info = client.inspect_node(directory, root_id)
                info_type = str(info.get("type") or info.get("nodeType") or "").strip().upper()
                info_id = str(info.get("fileId") or info.get("nodeId") or "").strip()
                readable = info_type == "FOLDER" and (not info_id or info_id == root_id)
                if not info:
                    error_text = "无法确认空间根目录类型"
                elif info_type != "FOLDER":
                    error_text = "根目录不是文件夹"
                elif info_id and info_id != root_id:
                    error_text = "根目录信息与空间不一致"
                else:
                    error_text = ""
                return {
                    **space,
                    "readable": readable,
                    "error": error_text,
                    "space_name": str(info.get("name") or space.get("space_name") or ""),
                }
            except AppError as exc:
                return {**space, "readable": False, "error": exc.message}

        with ThreadPoolExecutor(max_workers=4) as pool:
            enriched = list(pool.map(probe_space, spaces))
        return {"account_id": meta["id"], "spaces": enriched, "warnings": []}

    def list_folders(
        self,
        account_id: str,
        folder_id: str,
        *,
        space_id: str = "",
        space_type: str = "",
    ) -> dict[str, Any]:
        meta = self.get_account_meta(account_id)
        folder = str(folder_id or "").strip()
        workspace = str(space_id or "").strip()
        normalized_type = normalize_space_type(space_type)
        is_wiki = is_wiki_space_type(normalized_type)
        client = self._require_client()
        directory = self._runtime_dir_for_meta(meta)
        if is_wiki:
            if not workspace:
                raise AppError(CODE_BAD_REQUEST, "缺少知识库空间 ID", field="space_id")
            # 知识库根目录的 rootFolderId 可为空：folder_id 为空时不传 --folder 列库根。
            listing = client.list_wiki_folder(directory, workspace, folder)
        else:
            if not folder:
                raise AppError(CODE_BAD_REQUEST, "缺少文件夹 ID", field="folder_id")
            listing = client.list_folder(directory, folder)
        folders: list[dict[str, str]] = []
        for raw in listing.get("files") or []:
            item = _normalize_list_entry(raw, wiki=is_wiki)
            if item is None or item.get("type") != "FOLDER":
                continue
            folders.append({"folder_id": item["node_id"], "name": item["name"]})
        folders.sort(key=lambda item: item["name"].lower())
        return {
            "account_id": meta["id"],
            "folder_id": folder,
            "space_id": workspace,
            "space_type": normalized_type,
            "folders": folders,
            "truncated": bool(listing.get("truncated")),
        }

    def inspect_node(self, account_id: str, node_id: str) -> dict[str, Any]:
        meta = self.get_account_meta(account_id)
        client = self._require_client()
        return client.inspect_node(self._runtime_dir_for_meta(meta), str(node_id))

    def list_folder(
        self,
        account_id: str,
        folder_id: str,
        *,
        space_id: str = "",
        space_type: str = "",
    ) -> dict[str, Any]:
        meta = self.get_account_meta(account_id)
        client = self._require_client()
        directory = self._runtime_dir_for_meta(meta)
        if is_wiki_space_type(space_type):
            workspace = str(space_id or "").strip()
            if not workspace:
                raise AppError(CODE_BAD_REQUEST, "缺少知识库空间 ID", field="space_id")
            return client.list_wiki_folder(directory, workspace, str(folder_id or ""))
        return client.list_folder(directory, str(folder_id))

    def download_url(self, account_id: str, node_id: str) -> dict[str, Any]:
        meta = self.get_account_meta(account_id)
        client = self._require_client()
        return client.download_url(self._runtime_dir_for_meta(meta), str(node_id))

    def download_text(self, account_id: str, node_id: str, *, max_bytes: int = 512 * 1024) -> str:
        meta = self.get_account_meta(account_id)
        client = self._require_client()
        return client.download_text(
            self._runtime_dir_for_meta(meta), str(node_id), max_bytes=max_bytes
        )

    def upload_file(
        self,
        account_id: str,
        local_path: Path,
        *,
        folder_id: str = "",
        space_id: str = "",
        remote_name: str = "",
        overwrite_node_id: str = "",
        space_type: str = "",
    ) -> dict[str, Any]:
        meta = self.get_account_meta(account_id)
        client = self._require_client()
        directory = self._runtime_dir_for_meta(meta)
        is_wiki = is_wiki_space_type(space_type)
        result = client.upload_file(
            directory,
            Path(local_path),
            folder_id=folder_id,
            space_id=space_id,
            remote_name=remote_name,
            overwrite_node_id=overwrite_node_id,
            space_type=space_type,
        )
        # 回执缺少 nodeId 时，再列一次目标目录按名称补查，确保写后有稳定证据。
        if not result.get("node_id") and not overwrite_node_id and (folder_id or is_wiki):
            try:
                if is_wiki:
                    listing = client.list_wiki_folder(
                        directory, str(space_id or "").strip(), str(folder_id or "")
                    )
                else:
                    listing = client.list_folder(directory, folder_id)
                target_name = str(remote_name or Path(local_path).name)
                for raw in listing.get("files") or []:
                    item = _normalize_list_entry(raw, wiki=is_wiki)
                    if (
                        item is not None
                        and item.get("name") == target_name
                        and str(item.get("type") or "FILE").upper() != "FOLDER"
                    ):
                        result["node_id"] = item["node_id"]
                        result["name"] = item["name"]
                        result["size"] = item["size"]
                        break
            except AppError:
                pass
        return result

    def create_folder(
        self,
        account_id: str,
        name: str,
        *,
        folder_id: str = "",
        space_id: str = "",
        space_type: str = "",
    ) -> dict[str, Any]:
        meta = self.get_account_meta(account_id)
        client = self._require_client()
        return client.create_folder(
            self._runtime_dir_for_meta(meta),
            name,
            folder_id=folder_id,
            space_id=space_id,
            space_type=space_type,
        )

    def delete_node(
        self,
        account_id: str,
        node_id: str,
        *,
        space_id: str = "",
        space_type: str = "",
    ) -> dict[str, Any]:
        meta = self.get_account_meta(account_id)
        client = self._require_client()
        return client.delete_node(
            self._runtime_dir_for_meta(meta),
            node_id,
            space_id=space_id,
            space_type=space_type,
        )

    def scan_folder_tree(
        self,
        account_id: str,
        start_folder_id: str,
        *,
        depth: int = 3,
        space_type: str = "",
        space_id: str = "",
        max_folders: int = 200,
        max_files: int = 4000,
    ) -> dict[str, Any]:
        """有界 BFS 扫描：返回所有 ``.zip`` 与 ``.yml/.yaml`` 文件及警告。"""
        meta = self.get_account_meta(account_id)
        client = self._require_client()
        directory = self._runtime_dir_for_meta(meta)
        start = str(start_folder_id or "").strip()
        workspace = str(space_id or "").strip()
        is_wiki = is_wiki_space_type(space_type)
        if is_wiki:
            if not workspace:
                raise AppError(CODE_BAD_REQUEST, "缺少知识库空间 ID", field="space_id")
            # 知识库根节点可能没有 rootFolderId：空 start 表示从库根开始扫描。
        elif not start:
            raise AppError(CODE_BAD_REQUEST, "缺少扫描起始文件夹", field="folder_id")
        max_depth = max(1, min(5, int(depth or 3)))
        queue: list[tuple[str, str, int]] = [(start, "", 1)]
        visited: set[str] = set()
        files: list[dict[str, Any]] = []
        warnings: list[str] = []
        truncated = False
        scanned_folders = 0
        while queue:
            folder_id, folder_path, level = queue.pop(0)
            if folder_id in visited:
                continue
            visited.add(folder_id)
            scanned_folders += 1
            if scanned_folders > max_folders:
                truncated = True
                warnings.append(f"子目录数量超过上限 {max_folders}，已停止继续扫描")
                break
            try:
                if is_wiki:
                    listing = client.list_wiki_folder(directory, workspace, folder_id)
                else:
                    listing = client.list_folder(directory, folder_id)
            except AppError as exc:
                if level == 1:
                    raise
                warnings.append(
                    f"跳过无权限或读取失败的子目录：{folder_path or folder_id}（{exc.message}）"
                )
                continue
            if listing.get("truncated"):
                truncated = True
                warnings.append(f"目录分页未证明完整：{folder_path or '根目录'}")
            for raw in listing.get("files") or []:
                entry = _normalize_list_entry(raw, wiki=is_wiki)
                if entry is None:
                    continue
                # 目录判断大小写兼容：drive 的 FOLDER / wiki 的小写 folder 都归一成大写。
                entry_type = str(entry.get("type") or "").strip().upper()
                name = str(entry.get("name") or "")
                node_id = str(entry.get("node_id") or "")
                if not name or not node_id:
                    continue
                rel_path = f"{folder_path}/{name}" if folder_path else name
                if entry_type == "FOLDER":
                    if level < max_depth:
                        queue.append((node_id, rel_path, level + 1))
                    continue
                if name.lower().endswith((".zip", ".yml", ".yaml")):
                    if len(files) >= max_files:
                        truncated = True
                        warnings.append(f"文件数量超过上限 {max_files}，已停止继续收集")
                        break
                    files.append(
                        {
                            "node_id": node_id,
                            "name": name,
                            "size": _as_int(entry.get("size")),
                            "type": entry_type,
                            "folder_id": folder_id,
                            "folder_path": folder_path,
                            "rel_path": rel_path,
                        }
                    )
            if len(files) >= max_files:
                if not truncated:
                    truncated = True
                    warnings.append(f"文件数量达到上限 {max_files}，已停止继续收集")
                break
        return {"files": files, "warnings": warnings, "truncated": truncated}

    def collect_source_items(
        self,
        account_id: str,
        start_folder_id: str,
        *,
        depth: int = 3,
        space_type: str = "",
        space_id: str = "",
    ) -> dict[str, Any]:
        """扫描并按文件名/AppItem yml 规则生成仓库目录条目。"""
        scan = self.scan_folder_tree(
            account_id,
            start_folder_id,
            depth=depth,
            space_type=space_type,
            space_id=space_id,
        )

        def read_yml(node_id: str) -> str:
            return self.download_text(account_id, node_id)

        collected = collect_drive_items(scan["files"], read_yml=read_yml)
        warnings = [*scan.get("warnings", []), *collected.get("warnings", [])]
        if not collected.get("items"):
            warnings.append("所选目录未发现符合规则的钉盘应用包")
        return {
            "items": collected.get("items", []),
            "warnings": warnings,
            "truncated": bool(scan.get("truncated")),
        }

    # ------------------------------------------------------------- 生命周期

    def dispose(self) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
        for session in sessions:
            try:
                if session["status"] in ("pending", "starting"):
                    self.cancel_login(session["id"])
            except Exception:  # noqa: BLE001 - 关闭阶段尽力清理
                pass


__all__ = ["DingTalkService", "DingTalkClient"]
