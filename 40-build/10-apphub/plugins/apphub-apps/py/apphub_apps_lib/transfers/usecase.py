"""下载任务队列（P4）：并发上限 2、暂停/续传/取消清理、校验与安装登记。

构造约定：`TransferService(store, paths, apps, repositories)`。
后台线程用 `start()` 启动、`stop()` 停止；进程重启后暂停任务仍可通过
`resume()`/`resume_paused()` 续传（初始化只把遗留 downloading 标成 paused，
不会自动重启已完成或已取消任务）。
"""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
import urllib.parse
import uuid
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from apphub_apps_lib.apps import bundle_util as bundle_io
from apphub_apps_lib.apps.usecase import AppService
from apphub.application.shared.errors import (
    CODE_APP_INVALID,
    CODE_BAD_REQUEST,
    CODE_NOT_FOUND,
    CODE_REPO_LOCKED,
    CODE_TRANSFER_STATE,
    AppError,
)
from apphub_apps_lib.transfers.downloader import (
    DownloadControl,
    DownloadOutcome,
    download_file,
)
from apphub_apps_lib.transfers.model import transfer_view
from apphub_apps_lib.transfers.storage import TransferStore

MAX_CONCURRENT_DOWNLOADS = 2


class _TransferCanceled(Exception):
    """内部信号：安装准备阶段被取消，放弃提交。"""


class TransferService:
    def __init__(
        self, store, paths, apps: AppService, repositories, plugin_bridge=None
    ) -> None:
        self._store = store
        self._paths = paths
        self._paths.ensure()
        self._apps = apps
        self._repositories = repositories
        # P7 预留：应用包下载安装完成后通知插件部署桥（默认 None）。
        self._plugin_bridge = plugin_bridge
        self._transfers = TransferStore(store)
        self._max_concurrent = MAX_CONCURRENT_DOWNLOADS
        self._condition = threading.Condition()
        self._workers: dict[str, threading.Thread] = {}
        self._controls: dict[str, DownloadControl] = {}
        self._active: set[str] = set()
        self._stopping = False
        self._dispatcher: threading.Thread | None = None
        self._task_locks_guard = threading.Lock()
        self._task_locks: dict[str, threading.Lock] = {}
        # 插件部署结果（键 install_id）：拿到后缓存在内存，供列表/详情视图合并展示。
        # 桥自身也会落盘 plugin-deploy-status.json，重启后可通过 result_for_install 补读。
        self._plugin_deploy: dict[str, dict] = {}
        # P7：每个下载任务创建时记录的「下载后是否部署包内插件」勾选值。
        # 只保存在内存里：任务完成提交时消费，进程重启后旧任务按壳默认设置处理。
        self._deploy_plugins: dict[str, bool] = {}
        # 正在执行 cancel() 的任务：状态可能先落成 canceled，但清理路径与
        # 「清理未完成」错误要在稍后才写回；这段时间内绝不能允许清历史记录，
        # 否则会丢掉清理入口、留下无人认领的中间文件。
        self._cancel_guard = threading.Lock()
        self._canceling: dict[str, int] = {}
        # 创建任务时的查重 + 插入必须串行：并发双击会同时穿过 find_reusable。
        self._create_lock = threading.Lock()
        # 初始化恢复：上次进程退出时遗留的 downloading 没有工作线程了，
        # 标成 paused 保留断点；completed / canceled / failed 一律不动。
        for row in self._transfers.list_tasks():
            if row.get("state") == "downloading":
                self._transfers.update(
                    str(row["id"]), state="paused", speed_bps=0.0
                )

    def _bridge_call(self, method: str, *args, **kwargs):
        """调用 P7 插件包桥（可选）；桥异常不打断下载主流程。"""
        bridge = self._plugin_bridge
        fn = getattr(bridge, method, None) if bridge is not None else None
        if not callable(fn):
            return None
        try:
            return fn(*args, **kwargs)
        except Exception:  # noqa: BLE001 - 桥是旁路能力，不能把已完成下载标失败
            return None

    # ------------------------------------------------------------- 生命周期

    def start(self) -> None:
        """启动后台调度线程（幂等）；不会自动重启 completed/canceled。"""
        with self._condition:
            self._stopping = False
        self._ensure_dispatcher()
        self._dispatch()

    def stop(self) -> None:
        """停止调度并让工作线程保存断点；进行中的下载转为 paused。"""
        with self._condition:
            self._stopping = True
            controls = list(self._controls.values())
            self._condition.notify_all()
        for control in controls:
            control.stop_event.set()
        for worker in list(self._workers.values()):
            if worker is not threading.current_thread():
                worker.join(timeout=5.0)
        dispatcher = self._dispatcher
        if dispatcher is not None and dispatcher is not threading.current_thread():
            dispatcher.join(timeout=2.0)
        for row in self._transfers.list_tasks():
            if row.get("state") == "downloading":
                self._transfers.update(
                    str(row["id"]), state="paused", speed_bps=0.0
                )

    def resume_paused(self) -> list[str]:
        """恢复所有暂停中的任务（供进程重启后调用）。"""
        resumed: list[str] = []
        for row in self._transfers.list_tasks():
            if row.get("state") != "paused":
                continue
            try:
                self.resume(str(row["id"]))
                resumed.append(str(row["id"]))
            except AppError:
                continue
        return resumed

    # 主线程/其它调用方可能用更直观的名字；语义完全相同，保留别名减少耦合。
    def recover_paused(self) -> list[str]:
        return self.resume_paused()

    def recover(self) -> list[str]:
        return self.resume_paused()

    def _ensure_dispatcher(self) -> None:
        with self._condition:
            if self._stopping:
                return
            if self._dispatcher is not None and self._dispatcher.is_alive():
                return
            self._dispatcher = threading.Thread(
                target=self._dispatch_loop,
                name="apphub-transfer-dispatch",
                daemon=True,
            )
            self._dispatcher.start()

    def _task_lock(self, task_id: str) -> threading.Lock:
        with self._task_locks_guard:
            lock = self._task_locks.get(task_id)
            if lock is None:
                lock = threading.Lock()
                self._task_locks[task_id] = lock
            return lock

    def _plugin_deploy_for(self, install_id: str) -> dict | None:
        """取某个安装的插件部署结果（内存缓存优先，缺省向桥查一次）。"""
        ident = str(install_id or "")
        if not ident:
            return None
        cached = self._plugin_deploy.get(ident)
        if cached is not None:
            return cached
        getter = getattr(self._plugin_bridge, "result_for_install", None) if self._plugin_bridge else None
        if callable(getter):
            try:
                result = getter(ident)
            except Exception:  # noqa: BLE001 - 结果合并失败不能影响传输视图
                result = None
            if isinstance(result, dict):
                self._plugin_deploy[ident] = result
                return result
        return None

    def _view(self, row: dict) -> dict:
        """传输任务视图：有插件部署结果时合并为 `plugin_deploy`。"""
        view = transfer_view(row)
        deploy = self._plugin_deploy_for(str(row.get("install_id") or ""))
        if deploy is not None:
            view["plugin_deploy"] = deploy
        return view

    # ------------------------------------------------------------- 查询与创建

    def list_transfers(self) -> dict:
        self._repositories.require_unlocked()
        return {
            "tasks": [self._view(row) for row in self._transfers.list_tasks()]
        }

    def _require_task(self, task_id: str) -> dict:
        row = self._transfers.get(str(task_id))
        if row is None:
            raise AppError(CODE_NOT_FOUND, f"传输任务不存在：{task_id}", field="id")
        return row

    def start_download(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise AppError(CODE_BAD_REQUEST, "下载参数必须是对象", field="download")
        self._repositories.require_unlocked()
        source_id = str(payload.get("source_id") or "").strip()
        app_key = str(payload.get("app_key") or "").strip()
        version = str(payload.get("version") or "").strip()
        if not source_id or not app_key or not version:
            raise AppError(
                CODE_BAD_REQUEST,
                "source_id / app_key / version 不能为空",
                field="download",
            )
        self._repositories.require_readable(source_id)
        with self._create_lock:
            # 同 source + app_key + version 且未取消/失败的任务直接复用。
            reusable = self._transfers.find_reusable(source_id, app_key, version)
            if reusable is not None:
                return self._view(reusable)

            item_type_raw = payload.get("item_type")
            item_type = None
            if item_type_raw is not None and str(item_type_raw).strip() != "":
                try:
                    item_type = int(item_type_raw)
                except (TypeError, ValueError) as exc:
                    raise AppError(CODE_BAD_REQUEST, "item_type 必须是整数", field="item_type") from exc
            resolved = self._repositories.resolve_download(
                source_id,
                app_key,
                version,
                url=str(payload.get("url") or ""),
                init_file=str(payload.get("init_file") or ""),
                item_type=item_type,
            )
            task_id = uuid.uuid4().hex[:16]
            target_path = self._paths.downloads / f"{task_id}.download"
            part_path = self._paths.downloads / f"{task_id}.download.part"
            staging_path = self._paths.staging / f"install-{task_id}"
            cleanup_paths = [str(part_path), str(target_path), str(staging_path)]
            digest_expected = str(
                payload.get("digest") or resolved.get("digest") or ""
            ).strip()
            deploy_plugins_raw = payload.get("deploy_plugins")
            deploy_plugins = (
                deploy_plugins_raw if isinstance(deploy_plugins_raw, bool) else None
            )
            try:
                expected_size = int(
                    payload.get("size_bytes") or resolved.get("size_bytes") or 0
                )
            except (TypeError, ValueError):
                expected_size = 0
            now = time.time()
            row = {
                "id": task_id,
                "source_id": source_id,
                "app_key": app_key,
                "version": version,
                "name": str(payload.get("name") or resolved.get("name") or app_key),
                "url": str(resolved["url"]),
                "kind": "download",
                "state": "queued",
                "part_path": str(part_path),
                "target_path": str(target_path),
                "total_bytes": expected_size,
                "received_bytes": 0,
                "speed_bps": 0.0,
                "error": "",
                "digest_expected": digest_expected,
                "digest_actual": "",
                "etag": "",
                "install_id": "",
                "cleanup_paths": cleanup_paths,
                "created_at": now,
                "updated_at": now,
            }
            self._transfers.insert(row)
            if deploy_plugins is not None:
                # 记录到任务 id 上：下载/解压可能在后台线程里持续很久，
                # 提交安装时要按用户点击「确认下载」那一刻的勾选值执行。
                self._deploy_plugins[task_id] = deploy_plugins
        self._ensure_dispatcher()
        self._dispatch()
        return self._view(self._transfers.get(task_id) or row)

    # ------------------------------------------------------------- 控制动作

    def pause(self, task_id: str) -> dict:
        self._repositories.require_unlocked()
        self._require_task(task_id)
        with self._task_lock(str(task_id)):
            row = self._require_task(task_id)
            if row.get("state") not in ("queued", "downloading"):
                raise AppError(
                    CODE_TRANSFER_STATE,
                    f"当前状态不能暂停：{row.get('state')}",
                    field="state",
                )
            control = self._controls.get(str(task_id))
            if control is not None:
                control.pause_event.set()
            self._transfers.update(
                str(task_id), state="paused", speed_bps=0.0
            )
        with self._condition:
            self._condition.notify_all()
        return self._view(self._require_task(task_id))

    def resume(self, task_id: str) -> dict:
        self._repositories.require_unlocked()
        self._require_task(task_id)
        with self._task_lock(str(task_id)):
            row = self._require_task(task_id)
            self._repositories.require_readable(str(row["source_id"]))
            if row.get("state") != "paused":
                raise AppError(
                    CODE_TRANSFER_STATE,
                    f"当前状态不能继续：{row.get('state')}",
                    field="state",
                )
            self._transfers.update(
                str(task_id), state="queued", speed_bps=0.0, error=""
            )
        self._ensure_dispatcher()
        self._dispatch()
        return self._view(self._require_task(task_id))

    @contextmanager
    def _protect_history(self, key: str):
        # 取消和重试清理都要等文件操作结束后，才能允许删除传输记录。
        with self._cancel_guard:
            self._canceling[key] = self._canceling.get(key, 0) + 1
        try:
            yield
        finally:
            with self._cancel_guard:
                left = self._canceling.get(key, 0) - 1
                if left > 0:
                    self._canceling[key] = left
                else:
                    self._canceling.pop(key, None)

    def cancel(self, task_id: str) -> dict:
        self._repositories.require_unlocked()
        key = str(task_id)
        with self._protect_history(key):
            self._require_task(task_id)
            with self._task_lock(key):
                row = self._require_task(task_id)
                state = str(row.get("state") or "")
                if state == "completed":
                    raise AppError(
                        CODE_TRANSFER_STATE,
                        "已完成的任务不能取消（请使用卸载）",
                        field="state",
                    )
                if state != "canceled":
                    control = self._controls.get(key)
                    if control is not None:
                        control.cancel_event.set()
                        control.pause_event.set()
                    self._transfers.update(
                        key, state="canceled", speed_bps=0.0
                    )
            worker = self._workers.get(key)
            if worker is not None and worker is not threading.current_thread():
                worker.join(timeout=5.0)
            row = self._require_task(task_id)
            remaining = self._cleanup_paths_for_row(row)
            if remaining:
                self._transfers.update(
                    key,
                    cleanup_paths_json=json.dumps(remaining, ensure_ascii=False),
                    error=f"清理未完成：{len(remaining)} 项待重试",
                )
            else:
                self._transfers.update(
                    key, cleanup_paths_json="[]", error=""
                )
            return self._view(self._require_task(task_id))

    def clear_transfers(self, ids: list[str] | None = None) -> dict:
        """清理指定的已完成/已取消传输历史记录，返回 `{removed: number}`。

        安全口径：
        - `ids` 为空、缺失或不是字符串数组时绝不删全部（空/缺失直接返回 0）；
        - 只删 `completed` / `canceled` 且没有待清理残留的记录，`failed` 保留
          （它带着可重试的中间文件），`queued` / `downloading` / `paused` 绝不删；
        - 取消进行中（含取消后状态已落库、清理尚未写回的窗口）与下载线程仍在运行的
          任务都在内存快照里排除，并拼进同一条条件 SQL，确保不会失去清理入口；
        - 只删 transfers 表记录，安装记录与磁盘文件一律不动。
        """
        self._repositories.require_unlocked()
        if ids is None:
            return {"removed": 0}
        if not isinstance(ids, (list, tuple, set)):
            raise AppError(CODE_BAD_REQUEST, "ids 必须是字符串数组", field="ids")
        cleaned: list[str] = []
        seen: set[str] = set()
        for item in ids:
            if not isinstance(item, str):
                raise AppError(CODE_BAD_REQUEST, "ids 必须是字符串数组", field="ids")
            value = item.strip()
            if not value or value in seen:
                continue
            seen.add(value)
            cleaned.append(value)
        if not cleaned:
            return {"removed": 0}
        with self._cancel_guard:
            # _active / _workers 由 _condition 保护，先做一致快照；
            # 持有 _cancel_guard 直到 SQL 执行完，新的 cancel() 无法在这个窗口插队。
            with self._condition:
                blocked = set(self._canceling) | set(self._active) | set(self._workers)
            removed = self._transfers.delete_clearable(
                cleaned, exclude_ids=sorted(blocked)
            )
        return {"removed": int(removed)}

    def cleanup(self, task_id: str) -> dict:
        self._repositories.require_unlocked()
        with self._protect_history(str(task_id)):
            return self._retry_cleanup(task_id)

    def _retry_cleanup(self, task_id: str) -> dict:
        row = self._require_task(task_id)
        if row.get("state") not in ("canceled", "failed"):
            raise AppError(
                CODE_TRANSFER_STATE,
                f"只有已取消或失败的任务可以清理：{row.get('state')}",
                field="state",
            )
        remaining = self._cleanup_paths_for_row(row)
        if remaining:
            self._transfers.update(
                str(task_id),
                cleanup_paths_json=json.dumps(remaining, ensure_ascii=False),
                error=f"清理未完成：{len(remaining)} 项待重试",
            )
        else:
            updates: dict[str, Any] = {"cleanup_paths_json": "[]"}
            if row.get("state") == "canceled" or str(row.get("error") or "").startswith(
                "清理未完成"
            ):
                updates["error"] = ""
            self._transfers.update(str(task_id), **updates)
        return self._view(self._require_task(task_id))

    def _cleanup_paths_for_row(self, row: dict) -> list[str]:
        paths = self._transfers.decode_cleanup_paths(row)
        for extra in (
            row.get("part_path"),
            row.get("target_path"),
            str(self._paths.staging / f"install-{row.get('id', '')}"),
        ):
            value = str(extra or "").strip()
            if value and value not in paths:
                paths.append(value)
        remaining: list[str] = []
        for item in paths:
            target = Path(item)
            if not target.exists() and not target.is_symlink():
                continue
            if not bundle_io.remove_path_quiet(target):
                remaining.append(item)
        return remaining

    # ------------------------------------------------------------- 调度/线程

    def _dispatch_loop(self) -> None:
        while True:
            with self._condition:
                if self._stopping:
                    return
                queued = self._transfers.next_queued()
                if len(self._active) >= self._max_concurrent or queued is None:
                    timeout = 0.5 if queued is not None else 1.0
                    self._condition.wait(timeout=timeout)
                    continue
            self._dispatch()

    def _dispatch(self) -> None:
        threads: list[threading.Thread] = []
        with self._condition:
            if self._stopping:
                return
            while len(self._active) < self._max_concurrent:
                row = self._transfers.next_queued()
                if row is None:
                    break
                task_id = str(row["id"])
                if task_id in self._active:
                    break
                if not self._transfers.claim_queued(task_id):
                    continue
                control = DownloadControl()
                self._controls[task_id] = control
                self._active.add(task_id)
                thread = threading.Thread(
                    target=self._run_task,
                    args=(task_id, control),
                    name=f"apphub-transfer-{task_id[:8]}",
                    daemon=True,
                )
                self._workers[task_id] = thread
                threads.append(thread)
            self._condition.notify_all()
        for thread in threads:
            thread.start()

    def _run_task(self, task_id: str, control: DownloadControl) -> None:
        try:
            row = self._transfers.get(task_id)
            if row is None or row.get("state") in ("canceled", "paused"):
                return

            def poll_state() -> str:
                current = self._transfers.get(task_id)
                return str(current.get("state") or "") if current else ""

            def progress_cb(received: int, total: int, speed: float) -> None:
                self._transfers.update_progress(
                    task_id,
                    received_bytes=received,
                    total_bytes=total,
                    speed_bps=speed,
                )

            download_url = str(row.get("url") or "")
            download_headers: dict[str, str] = {}
            source_row = (
                self._repositories.get_source_raw(str(row.get("source_id") or "")) or {}
            )
            if str(source_row.get("protocol") or "").strip().lower() == "dingtalk":
                # 钉盘下载地址是带时效的临时 URL：每次真正开跑（含暂停恢复/重启续传）
                # 都用授权重新换一次，避免拿过期地址硬下。
                resolved = self._repositories.resolve_download(
                    str(row.get("source_id") or ""),
                    str(row.get("app_key") or ""),
                    str(row.get("version") or ""),
                )
                download_url = str(resolved.get("url") or "")
                resolved_size = int(resolved.get("size_bytes") or 0)
                if resolved_size and not int(row.get("total_bytes") or 0):
                    self._transfers.update(task_id, total_bytes=resolved_size)
                raw_headers = resolved.get("headers")
                if isinstance(raw_headers, dict):
                    download_headers = {
                        str(key): str(value)
                        for key, value in raw_headers.items()
                        if str(key).strip() and str(value)
                    }

            outcome = download_file(
                url=download_url,
                part_path=Path(str(row.get("part_path") or "")),
                target_path=Path(str(row.get("target_path") or "")),
                control=control,
                poll_state=poll_state,
                expected_total=int(row.get("total_bytes") or 0),
                etag=str(row.get("etag") or ""),
                token=self._repositories.source_auth_token(
                    str(row["source_id"]), download_url
                ),
                headers=download_headers,
                progress_cb=progress_cb,
            )
            if outcome.status == "canceled":
                return
            if outcome.status == "paused":
                self._set_paused(task_id, outcome)
                return
            if outcome.status == "error":
                self._set_failed(task_id, outcome.error, outcome=outcome)
                return

            part = Path(str(row.get("part_path") or ""))
            target = Path(str(row.get("target_path") or ""))
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                if target.exists():
                    target.unlink()
                os.replace(part, target)
            except OSError:
                try:
                    shutil.copy2(part, target)
                    bundle_io.remove_path_quiet(part)
                except OSError as exc:
                    self._set_failed(
                        task_id, f"保存下载文件失败：{exc}", outcome=outcome
                    )
                    return

            actual = bundle_io.sha256_file(target)
            expected = str(row.get("digest_expected") or "").strip()
            if expected and actual.lower() != expected.lower():
                self._set_failed(
                    task_id,
                    f"SHA-256 校验失败：期望 {expected}，实际 {actual}",
                    outcome=outcome,
                    digest_actual=actual,
                )
                return
            if control.cancel_event.is_set():
                return
            self._commit_install(
                task_id, row, target, actual, expected, outcome, control
            )
        except Exception as exc:  # noqa: BLE001 - 线程不能把异常抛丢
            current = self._transfers.get(task_id) or {}
            if current.get("state") not in ("canceled", "paused"):
                self._set_failed(task_id, f"下载任务异常：{exc}")
        finally:
            with self._condition:
                self._active.discard(task_id)
                self._workers.pop(task_id, None)
                self._controls.pop(task_id, None)
                self._condition.notify_all()
            self._dispatch()

    def _set_paused(self, task_id: str, outcome: DownloadOutcome) -> None:
        row = self._transfers.get(task_id) or {}
        if row.get("state") == "canceled":
            return
        self._transfers.update(
            task_id,
            state="paused",
            received_bytes=int(outcome.received),
            total_bytes=int(outcome.total or row.get("total_bytes") or 0),
            speed_bps=0.0,
            etag=str(outcome.etag or row.get("etag") or ""),
            error="",
        )

    def _set_failed(
        self,
        task_id: str,
        error: str,
        *,
        outcome: DownloadOutcome | None = None,
        digest_actual: str = "",
    ) -> None:
        row = self._transfers.get(task_id) or {}
        if row.get("state") == "canceled":
            return
        fields: dict[str, Any] = {
            "state": "failed",
            "error": str(error or "下载失败"),
            "speed_bps": 0.0,
        }
        if outcome is not None:
            fields["received_bytes"] = int(outcome.received)
            fields["total_bytes"] = int(outcome.total or row.get("total_bytes") or 0)
            fields["etag"] = str(outcome.etag or row.get("etag") or "")
        if digest_actual:
            fields["digest_actual"] = digest_actual
        self._transfers.update(task_id, **fields)

    # ------------------------------------------------------------- 安装

    def _prepare_install(
        self,
        task_id: str,
        row: dict,
        target: Path,
        actual_digest: str,
        expected_digest: str,
    ) -> dict:
        """把下载文件变成待提交的暂存目录（解压/复制），不碰正式安装目录。"""
        source_id = str(row.get("source_id") or "")
        app_key = str(row.get("app_key") or "")
        version = str(row.get("version") or "")
        catalog = None
        try:
            catalog = self._repositories.get_catalog_item(source_id, app_key, version)
        except Exception:  # noqa: BLE001 - 目录缓存取不到不影响安装
            catalog = None
        init_file = ""
        if catalog:
            init_file = str(catalog.get("init_file") or "")
            extra = catalog.get("extra") or {}
            if not init_file and isinstance(extra, dict):
                init_file = str(extra.get("filename") or "")
        if not init_file:
            parsed = urllib.parse.urlparse(str(row.get("url") or ""))
            basename = ""
            if parsed.scheme:
                basename = Path(urllib.parse.unquote(parsed.path)).name
            else:
                basename = Path(str(row.get("url") or "")).name
            if basename and not basename.lower().endswith(".zip"):
                init_file = basename
        if init_file:
            # 入口路径来自远端目录，必须压成包内相对路径，绝不能带绝对路径或 `..` 越出暂存区。
            normalized_init = init_file.replace("\\", "/").strip()
            if (
                not normalized_init
                or normalized_init.startswith("/")
                or (len(normalized_init) > 1 and normalized_init[1] == ":")
                or ".." in normalized_init.split("/")
            ):
                raise AppError(
                    CODE_APP_INVALID,
                    f"源目录里的入口路径非法：{init_file}",
                    field="init_file",
                )
            init_file = normalized_init

        app_id = AppService.catalog_app_id(source_id, app_key)
        final_dir = self._apps.managed_target_dir(app_id, version)
        staging = self._paths.staging / f"install-{task_id}"
        bundle_io.remove_path_quiet(staging)
        staging.mkdir(parents=True, exist_ok=True)
        try:
            if zipfile.is_zipfile(target):
                try:
                    bundle_io.safe_extract_zip(target, staging)
                except ValueError as exc:
                    raise AppError(CODE_APP_INVALID, f"ZIP 解压失败：{exc}") from exc
                entry = (
                    bundle_io.detect_entry_in_dir(staging, preferred=init_file)
                    if init_file
                    else ""
                )
                if not entry:
                    entry = bundle_io.detect_entry_in_dir(staging)
                manifest = bundle_io.build_file_manifest(staging)
            else:
                fallback_name = f"{app_key}_{version}.bin"
                raw_name = Path(init_file).name if init_file else fallback_name
                filename = bundle_io.sanitize_filename(raw_name, fallback=fallback_name)
                dest = staging / filename
                shutil.copy2(target, dest)
                entry = filename
                manifest = [{"path": filename, "size": dest.stat().st_size}]
        except Exception:
            bundle_io.remove_path_quiet(staging)
            raise

        source_row = self._repositories.get_source_raw(source_id) or {}
        return {
            "app_id": app_id,
            "app_key": app_key,
            "version": version,
            "name": str(row.get("name") or app_key),
            "staging": staging,
            "final_dir": final_dir,
            "entry": entry,
            "manifest": manifest,
            "digest": actual_digest,
            "risk": "verified" if expected_digest else "unverified",
            "size_bytes": target.stat().st_size,
            "source_id": source_id,
            "source_url": str(source_row.get("url") or ""),
        }

    def _commit_install(
        self,
        task_id: str,
        row: dict,
        target: Path,
        actual_digest: str,
        expected_digest: str,
        outcome: DownloadOutcome,
        control: DownloadControl,
    ) -> None:
        try:
            prepared = self._prepare_install(
                task_id, row, target, actual_digest, expected_digest
            )
        except AppError as exc:
            self._set_failed(
                task_id, exc.message, outcome=outcome, digest_actual=actual_digest
            )
            return
        except Exception as exc:  # noqa: BLE001
            self._set_failed(
                task_id,
                f"安装准备失败：{exc}",
                outcome=outcome,
                digest_actual=actual_digest,
            )
            return

        staging: Path = prepared["staging"]
        final_dir: Path = prepared["final_dir"]
        # 准备阶段没有拿任务锁；如果期间被取消，这里直接放弃且不登记。
        current = self._transfers.get(task_id) or {}
        if control.cancel_event.is_set() or current.get("state") == "canceled":
            bundle_io.remove_path_quiet(staging)
            return

        with self._task_lock(task_id):
            current = self._transfers.get(task_id) or {}
            if current.get("state") == "canceled":
                bundle_io.remove_path_quiet(staging)
                return
            try:
                final_dir.parent.mkdir(parents=True, exist_ok=True)
                if final_dir.exists() and not bundle_io.remove_path_quiet(final_dir):
                    raise AppError(CODE_APP_INVALID, f"无法替换安装目录：{final_dir}")
                shutil.move(str(staging), str(final_dir))
                install = self._apps.register_managed_install(
                    app_id=str(prepared["app_id"]),
                    app_key=str(prepared["app_key"]),
                    version=str(prepared["version"]),
                    name=str(prepared["name"]),
                    install_path=str(final_dir),
                    entry=str(prepared["entry"]),
                    args=[],
                    source_id=str(prepared["source_id"]),
                    source_url=str(prepared["source_url"]),
                    digest=str(prepared["digest"]),
                    size_bytes=int(prepared["size_bytes"]),
                    risk=str(prepared["risk"]),
                    manifest=prepared["manifest"],
                )
            except Exception as exc:  # noqa: BLE001 - 提交失败要清理暂存/半成品
                bundle_io.remove_path_quiet(staging)
                if final_dir.exists() and not self._apps.find_install(
                    app_id=str(prepared["app_id"]),
                    version=str(prepared["version"]),
                    source_id=str(prepared["source_id"]),
                ):
                    bundle_io.remove_path_quiet(final_dir)
                self._set_failed(
                    task_id,
                    f"安装失败：{exc}",
                    outcome=outcome,
                    digest_actual=actual_digest,
                )
                return
            self._transfers.update(
                task_id,
                state="completed",
                total_bytes=int(outcome.total or outcome.received),
                received_bytes=int(outcome.received),
                speed_bps=0.0,
                digest_actual=actual_digest,
                install_id=str(install["id"]),
                error=str(outcome.note or ""),
                etag=str(outcome.etag or row.get("etag") or ""),
                cleanup_paths_json="[]",
            )
            # 安装完成：交给插件包桥决定是否按需部署包内插件（P7 接线）。
            # 应用安装已经成功；这里只旁路记结果，绝不因插件失败回滚应用文件。
            # 用户在下载确认弹窗里明确勾选/取消了「部署并启用」时，以勾选值为准；
            # 未提供（旧客户端 / 非弹窗路径）则保持默认，由壳读取 auto_deploy_plugins。
            deploy_plugins = self._deploy_plugins.pop(task_id, None)
            if deploy_plugins is None:
                deploy_result = self._bridge_call("deploy_from_install", install)
            else:
                deploy_result = self._bridge_call(
                    "deploy_from_install", install, {"deploy": bool(deploy_plugins)}
                )
            install_id = str(install.get("id") or "")
            if isinstance(deploy_result, dict) and install_id:
                self._plugin_deploy[install_id] = deploy_result
        # 安装成功：下载临时文件不再需要，尽力清理；失败也不影响已完成状态。
        bundle_io.remove_path_quiet(target)
        bundle_io.remove_path_quiet(Path(str(row.get("part_path") or "")))

    # ------------------------------------------------------------- 测试辅助

    def wait_idle(self, timeout: float = 10.0) -> bool:
        """等所有排队/进行中的任务结束（暂停任务不计入），供测试与联调使用。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self._condition:
                active = len(self._active)
            queued = self._transfers.next_queued()
            if active == 0 and queued is None:
                return True
            time.sleep(0.02)
        return False


__all__ = ["TransferService", "MAX_CONCURRENT_DOWNLOADS"]
