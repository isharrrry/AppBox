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
        for space_type in ("mySpace", "orgSpace"):
            cursor = ""
            finished = False
            for _page in range(50):
                args = ["wiki", "space", "list", "--type", space_type]
                if cursor:
                    args += ["--cursor", cursor]
                payload = self._runner.run_json(args, env=env, timeout=60.0)
                result = payload.get("result") if isinstance(payload.get("result"), dict) else {}
                items = result.get("items") if isinstance(result.get("items"), list) else []
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    space_id = str(item.get("spaceId") or "").strip()
                    root_folder_id = str(item.get("rootFolderId") or "").strip()
                    if not space_id and not root_folder_id:
                        continue
                    spaces.append(
                        {
                            "space_id": space_id,
                            "space_name": str(
                                item.get("spaceName") or space_id or root_folder_id
                            ).strip(),
                            "space_type": str(item.get("spaceType") or space_type).strip(),
                            "root_folder_id": root_folder_id,
                            "create_time": item.get("createTime"),
                            "modify_time": item.get("modifyTime"),
                        }
                    )
                next_token = (
                    result.get("nextToken")
                    or result.get("next_token")
                    or payload.get("nextToken")
                    or payload.get("next_token")
                    or ""
                )
                if next_token and str(next_token) != cursor:
                    cursor = str(next_token)
                    continue
                finished = True
                break
            if not finished:
                raise AppError(
                    CODE_BAD_REQUEST,
                    f"钉盘空间列表分页超过上限（{space_type}），未完整读取",
                    field="dingtalk",
                )
        return spaces

    def inspect_node(self, account_dir: Path, node_id: str) -> dict[str, Any]:
        payload = self._runner.run_json(
            ["drive", "+inspect", "--node", str(node_id)],
            env=self._env(account_dir),
            timeout=60.0,
        )
        candidates: list[Any] = [payload]
        for key in ("result", "data"):
            block = payload.get(key)
            if isinstance(block, dict):
                candidates.append(block)
                for subkey in ("data", "result"):
                    nested = block.get(subkey)
                    if isinstance(nested, dict):
                        candidates.append(nested)
        for block in candidates:
            if not isinstance(block, dict):
                continue
            if isinstance(block.get("file"), dict):
                return dict(block["file"])
            if block.get("fileId") or block.get("nodeId") or block.get("type"):
                return dict(block)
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
        timeout: float = 900.0,
    ) -> dict[str, Any]:
        """上传工作目录内的普通文件；本地文件名会用作相对 --file 参数。"""
        source = Path(local_path)
        if not source.is_file():
            raise AppError(CODE_BAD_REQUEST, f"待上传文件不存在：{source}", field="dingtalk")
        args = ["drive", "+upload", "--file", source.name, "--yes"]
        if remote_name:
            args += ["--file-name", str(remote_name)]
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
        return _extract_node_result(payload, fallback_name=remote_name or source.name)

    def create_folder(
        self,
        account_dir: Path,
        name: str,
        *,
        folder_id: str = "",
        space_id: str = "",
    ) -> dict[str, Any]:
        args = ["drive", "+create-folder", "--name", str(name)]
        if folder_id:
            args += ["--folder", str(folder_id)]
        if space_id:
            args += ["--space-id", str(space_id)]
        payload = self._runner.run_json(
            args, env=self._env(account_dir), timeout=60.0
        )
        return _extract_node_result(payload, fallback_name=str(name))

    def delete_node(self, account_dir: Path, node_id: str) -> dict[str, Any]:
        payload = self._runner.run_json(
            ["drive", "+delete", "--node", str(node_id), "--yes"],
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


def _normalize_drive_entry(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    node_id = str(item.get("nodeId") or item.get("fileId") or "").strip()
    name = str(item.get("name") or "").strip()
    if not node_id or not name:
        return None
    entry_type = str(item.get("type") or "FILE").upper()
    return {
        "node_id": node_id,
        "name": name,
        "type": entry_type,
        "size": int(item.get("fileSize") or item.get("size") or 0),
        "dentry_id": str(item.get("dentryId") or ""),
    }


def _extract_node_result(payload: dict[str, Any], *, fallback_name: str = "") -> dict[str, Any]:
    """从 ``+upload`` / ``+create-folder`` 的回执里尽量提取稳定节点信息。"""
    candidates: list[dict[str, Any]] = []
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    nested = data.get("data") if isinstance(data.get("data"), dict) else {}
    for block in (data, nested, payload):
        if not isinstance(block, dict):
            continue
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
            or ""
        ).strip()
        name = str(block.get("name") or "").strip()
        size = int(block.get("size") or block.get("fileSize") or 0)
        if node_id:
            break
    return {
        "node_id": node_id,
        "name": name or fallback_name,
        "size": size,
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
        slot_dir = self._slots_root / session_id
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
            root_id = str(space.get("root_folder_id") or "")
            if not root_id:
                return {**space, "readable": False, "error": "空间缺少根目录 ID"}
            try:
                info = client.inspect_node(directory, root_id)
                info_type = str(info.get("type") or "").upper()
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

    def list_folders(self, account_id: str, folder_id: str) -> dict[str, Any]:
        meta = self.get_account_meta(account_id)
        folder = str(folder_id or "").strip()
        if not folder:
            raise AppError(CODE_BAD_REQUEST, "缺少文件夹 ID", field="folder_id")
        client = self._require_client()
        directory = self._runtime_dir_for_meta(meta)
        listing = client.list_folder(directory, folder)
        folders = [
            {"folder_id": item["node_id"], "name": item["name"]}
            for item in listing.get("files") or []
            if item.get("type") == "FOLDER"
        ]
        folders.sort(key=lambda item: item["name"].lower())
        return {
            "account_id": meta["id"],
            "folder_id": folder,
            "folders": folders,
            "truncated": bool(listing.get("truncated")),
        }

    def inspect_node(self, account_id: str, node_id: str) -> dict[str, Any]:
        meta = self.get_account_meta(account_id)
        client = self._require_client()
        return client.inspect_node(self._runtime_dir_for_meta(meta), str(node_id))

    def list_folder(self, account_id: str, folder_id: str) -> dict[str, Any]:
        meta = self.get_account_meta(account_id)
        client = self._require_client()
        return client.list_folder(self._runtime_dir_for_meta(meta), str(folder_id))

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
    ) -> dict[str, Any]:
        meta = self.get_account_meta(account_id)
        client = self._require_client()
        result = client.upload_file(
            self._runtime_dir_for_meta(meta),
            Path(local_path),
            folder_id=folder_id,
            space_id=space_id,
            remote_name=remote_name,
            overwrite_node_id=overwrite_node_id,
        )
        # 回执缺少 nodeId 时，再列一次目标目录按名称补查，确保写后有稳定证据。
        if not result.get("node_id") and not overwrite_node_id and folder_id:
            try:
                listing = client.list_folder(self._runtime_dir_for_meta(meta), folder_id)
                target_name = str(remote_name or Path(local_path).name)
                for item in listing.get("files") or []:
                    if item.get("name") == target_name:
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
    ) -> dict[str, Any]:
        meta = self.get_account_meta(account_id)
        client = self._require_client()
        return client.create_folder(
            self._runtime_dir_for_meta(meta),
            name,
            folder_id=folder_id,
            space_id=space_id,
        )

    def delete_node(self, account_id: str, node_id: str) -> dict[str, Any]:
        meta = self.get_account_meta(account_id)
        client = self._require_client()
        return client.delete_node(self._runtime_dir_for_meta(meta), node_id)

    def scan_folder_tree(
        self,
        account_id: str,
        start_folder_id: str,
        *,
        depth: int = 3,
        max_folders: int = 200,
        max_files: int = 4000,
    ) -> dict[str, Any]:
        """有界 BFS 扫描：返回所有 ``.zip`` 与 ``.yml/.yaml`` 文件及警告。"""
        meta = self.get_account_meta(account_id)
        client = self._require_client()
        directory = self._runtime_dir_for_meta(meta)
        start = str(start_folder_id or "").strip()
        if not start:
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
            for entry in listing.get("files") or []:
                entry_type = str(entry.get("type") or "").upper()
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
                            "size": int(entry.get("size") or 0),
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
        self, account_id: str, start_folder_id: str, *, depth: int = 3
    ) -> dict[str, Any]:
        """扫描并按文件名/AppItem yml 规则生成仓库目录条目。"""
        scan = self.scan_folder_tree(account_id, start_folder_id, depth=depth)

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
