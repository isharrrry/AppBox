"""插件部署/卸载事务日志与启动期崩溃恢复（计划 §5.5 / §4.3 启动步骤 4）。

事务阶段（落盘 `data/plugin-ops.json`，每步原子写）：
- 安装：`staged → copied → registered → done`
- 卸载：`disposing → disabled → moved_to_trash → done`

恢复原则（保守，不擅自启用）：
- 任何 `.staging-*` 残留先清掉（复制未完成的半成品）；
- 安装中断在 `copied`（尚未 `registered`）且目录清单校验通过 → 补登记为 `disabled`；
  损坏的目录移到 `data/.trash/`；
- 卸载中断在 `disposing` → 目录保留、状态恢复为 `disabled`；
- 卸载中断在 `disabled`/`moved_to_trash` → `pinned` 的保留为 `disabled`，其余完成移入 `.trash`；
- 单条处理失败保留记录并写 `last_error`，下次启动可重试（对应「待清理」展示）。
"""

from __future__ import annotations

import json
import logging
import shutil
import threading
import time
import uuid
from pathlib import Path

from apphub.adapters.outbound.pluginhost.package_installer import PackageInstaller
from apphub.adapters.outbound.pluginhost.state_store import atomic_write_json
from apphub.application.pluginhost.manifest import load_manifest_file
from apphub.application.shared.errors import AppError

logger = logging.getLogger("apphub.pluginhost.recovery")

OPS_VERSION = 1
_OPS_LOCK = threading.RLock()


def _normalize_payload(raw) -> dict:
    """兼容 list / `{operations:[...]}` / `{ops:[...]}` / `{operations:{id:{...}}}` 几种写法。"""
    operations: list[dict] = []
    if isinstance(raw, list):
        operations = [dict(item) for item in raw if isinstance(item, dict)]
    elif isinstance(raw, dict):
        source = raw.get("operations")
        if source is None:
            source = raw.get("ops")
        if isinstance(source, list):
            operations = [dict(item) for item in source if isinstance(item, dict)]
        elif isinstance(source, dict):
            for op_id, item in source.items():
                if isinstance(item, dict):
                    entry = dict(item)
                    entry.setdefault("op_id", str(op_id))
                    operations.append(entry)
    return {"version": OPS_VERSION, "operations": operations}


def load_operations(ops_path: Path) -> dict:
    """读取操作日志；文件不存在或损坏时返回空日志（损坏不阻塞启动）。"""
    path = Path(ops_path)
    if not path.is_file():
        return {"version": OPS_VERSION, "operations": []}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.warning("插件操作日志损坏，按空日志处理：%s", path)
        return {"version": OPS_VERSION, "operations": []}
    return _normalize_payload(raw)


def _save_operations(ops_path: Path, payload: dict) -> None:
    atomic_write_json(Path(ops_path), payload)


def begin_operation(ops_path: Path, *, op: str, stage: str = "staged", plugin_id: str = "", dir_name: str = "", **extra) -> dict:
    """登记一条新事务并返回记录（含 `op_id`）。"""
    with _OPS_LOCK:
        payload = load_operations(ops_path)
        op_id = uuid.uuid4().hex[:12]
        record = {
            "op_id": op_id,
            "op": op,
            "stage": stage,
            "plugin_id": plugin_id,
            "dir_name": dir_name,
            "created_at": time.time(),
        }
        for key, value in extra.items():
            if value is not None:
                record[key] = value
        payload["operations"].append(record)
        _save_operations(ops_path, payload)
        return dict(record)


def update_operation(ops_path: Path, op_id: str, *, stage: str | None = None, **fields) -> dict | None:
    """推进某条事务阶段（原子写）；找不到返回 None。"""
    with _OPS_LOCK:
        payload = load_operations(ops_path)
        for record in payload["operations"]:
            if record.get("op_id") != op_id:
                continue
            if stage is not None:
                record["stage"] = stage
            for key, value in fields.items():
                if value is not None:
                    record[key] = value
            record["updated_at"] = time.time()
            _save_operations(ops_path, payload)
            return dict(record)
        return None


def finish_operation(ops_path: Path, op_id: str) -> None:
    """事务完成：从日志中移除该条（空日志保留空结构，便于诊断/测试读取）。"""
    with _OPS_LOCK:
        payload = load_operations(ops_path)
        before = len(payload["operations"])
        payload["operations"] = [r for r in payload["operations"] if r.get("op_id") != op_id]
        if len(payload["operations"]) != before or Path(ops_path).is_file():
            _save_operations(ops_path, payload)


# ------------------------------------------------------------------ 恢复辅助


def _safe_inside(path: Path, root: Path) -> bool:
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
        return True
    except (OSError, ValueError):
        return False


def _resolve_target(plugins_dir: Path, dir_name: str, plugin_dir: str | None) -> Path | None:
    """定位事务涉及的插件目录；只接受 `plugins_dir` 直属子目录，防越界。"""
    if dir_name:
        candidate = plugins_dir / dir_name
        return candidate if candidate.parent.resolve() == plugins_dir.resolve() else None
    if plugin_dir:
        candidate = Path(plugin_dir)
        if candidate.parent.resolve() == plugins_dir.resolve():
            return candidate
    return None


def _find_plugin_dir(plugins_dir: Path, plugin_id: str, version: str | None = None) -> Path | None:
    if version:
        candidate = plugins_dir / f"{plugin_id}@{version}"
        if candidate.exists():
            return candidate
    matches = sorted(
        entry
        for entry in plugins_dir.glob(f"{plugin_id}@*")
        if entry.is_dir() and not entry.name.startswith(".")
    ) if plugins_dir.is_dir() else []
    return matches[-1] if matches else None


def _has_other_version(plugins_dir: Path, plugin_id: str, exclude_name: str = "") -> bool:
    if not plugins_dir.is_dir():
        return False
    for entry in plugins_dir.iterdir():
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        if entry.name == exclude_name:
            continue
        if entry.name.startswith(f"{plugin_id}@") and (entry / "manifest.json").is_file():
            return True
    return False


def _register_disabled(state_store, plugin_id: str, *, origin: str = "manual", keep_origin: bool = True) -> None:
    if state_store is None or not plugin_id:
        return

    def mut(state: dict) -> None:
        entry = state["plugins"].get(plugin_id)
        if entry is None:
            state["plugins"][plugin_id] = {
                "enabled": False,
                "consent_digest": None,
                "pinned": False,
                "origin": origin or "manual",
                "install_refs": [],
            }
            return
        entry["enabled"] = False
        if not keep_origin:
            entry["origin"] = origin or entry.get("origin") or "manual"

    state_store.update(mut)


def _remove_state_entry(state_store, plugin_id: str) -> None:
    if state_store is None or not plugin_id:
        return

    def mut(state: dict) -> None:
        state["plugins"].pop(plugin_id, None)

    state_store.update(mut)


def _cleanup_staging(plugins_dir: Path, installer) -> list[str]:
    """清理全部 `.staging-*` 残留目录。"""
    removed: list[str] = []
    if installer is not None and hasattr(installer, "cleanup_staging"):
        try:
            removed = list(installer.cleanup_staging())
        except Exception:  # noqa: BLE001
            logger.warning("installer.cleanup_staging 失败，回退内置清理", exc_info=True)
    if plugins_dir.is_dir():
        for entry in plugins_dir.glob(".staging-*"):
            if entry.is_dir():
                try:
                    shutil.rmtree(entry, ignore_errors=True)
                    if entry.name not in removed:
                        removed.append(entry.name)
                except OSError:
                    logger.warning("清理残留暂存目录失败：%s", entry)
    return removed


def _recover_install_record(record: dict, plugins_dir: Path, state_store, installer, summary: dict) -> str:
    stage = str(record.get("stage") or "").lower()
    plugin_id = str(record.get("plugin_id") or record.get("id") or "")
    dir_name = str(record.get("dir_name") or record.get("dirName") or "")
    if not plugin_id and dir_name and "@" in dir_name:
        plugin_id = dir_name.split("@", 1)[0]
    # 显式记录的暂存目录也要清掉（可能在 plugins_dir 下但不是标准 .staging 名）
    staging = record.get("staging_dir") or record.get("staging")
    if staging:
        staging_path = Path(staging)
        if _safe_inside(staging_path, plugins_dir) and staging_path.exists():
            shutil.rmtree(staging_path, ignore_errors=True)
    if stage == "done":
        return "done"
    target = _resolve_target(plugins_dir, dir_name, record.get("plugin_dir") or record.get("path"))
    if target is None:
        target = _find_plugin_dir(plugins_dir, plugin_id) if plugin_id else None
    if target is None or not target.exists():
        # 目标目录不存在说明复制阶段没落位，清理记录即可
        return "done"
    if stage in ("staged", "copied"):
        try:
            manifest = load_manifest_file(target / "manifest.json", dir_name=target.name, check_entry_files=True)
        except AppError:
            # 目录不完整/清单损坏：移入 .trash，绝不补登记
            installer.move_to_trash(target.name)
            summary["trashed"].append(target.name)
            if plugin_id and not _has_other_version(plugins_dir, plugin_id, target.name):
                _remove_state_entry(state_store, plugin_id)
            return "done"
        pid = plugin_id or manifest.id
        _register_disabled(state_store, pid, origin=str(record.get("origin") or "manual"))
        summary["registered"].append(pid)
        return "done"
    # registered 但未 done：状态已登记，无需改动，直接收尾
    return "done"


def _recover_uninstall_record(record: dict, plugins_dir: Path, state_store, installer, summary: dict) -> str:
    stage = str(record.get("stage") or "").lower()
    plugin_id = str(record.get("plugin_id") or record.get("id") or "")
    dir_name = str(record.get("dir_name") or record.get("dirName") or "")
    if not plugin_id and dir_name and "@" in dir_name:
        plugin_id = dir_name.split("@", 1)[0]
    if stage == "done":
        return "done"
    target = _resolve_target(plugins_dir, dir_name, record.get("plugin_dir") or record.get("path"))
    if target is None and plugin_id:
        target = _find_plugin_dir(plugins_dir, plugin_id, record.get("version"))

    if stage in ("disposing", "dispose"):
        # 刚进入卸载（dispose 尚未结束）：保守恢复为已禁用、目录保留
        _register_disabled(state_store, plugin_id, origin=str(record.get("origin") or "manual"))
        summary["restored"].append(plugin_id)
        return "done"

    pinned = False
    if plugin_id and state_store is not None:
        try:
            pinned = bool(state_store.plugin(plugin_id).get("pinned"))
        except Exception:  # noqa: BLE001
            pinned = False
    if pinned:
        # pinned 插件不可自动移除：保留目录并恢复为 disabled
        _register_disabled(state_store, plugin_id, origin=str(record.get("origin") or "manual"))
        summary["restored"].append(plugin_id)
        return "done"

    if target is not None and target.exists():
        installer.move_to_trash(target.name)
        summary["trashed"].append(target.name)
    # 完成卸载：若该 id 没有其它版本残留，去掉期望态记录
    if plugin_id and not _has_other_version(plugins_dir, plugin_id, target.name if target else ""):
        _remove_state_entry(state_store, plugin_id)
    return "done"


def recover_plugin_operations(ops_path, plugins_dir, state_store, installer=None) -> dict:
    """启动早期（任何插件 Python 执行前）调用的事务恢复入口。

    返回摘要：`{cleaned_staging, registered, trashed, restored, completed, failed, remaining}`。
    """
    ops_path = Path(ops_path)
    plugins_dir = Path(plugins_dir)
    if installer is None:
        installer = PackageInstaller(plugins_dir)
    summary: dict = {
        "cleaned_staging": [],
        "registered": [],
        "trashed": [],
        "restored": [],
        "completed": [],
        "failed": [],
        "remaining": 0,
    }
    summary["cleaned_staging"] = _cleanup_staging(plugins_dir, installer)
    payload = load_operations(ops_path)
    operations = payload.get("operations") or []
    if not operations:
        return summary

    remaining: list[dict] = []
    for record in operations:
        kind = str(
            record.get("op")
            or record.get("kind")
            or record.get("action")
            or record.get("operation")
            or record.get("type")
            or ""
        ).lower()
        stage = str(record.get("stage") or "").lower()
        if not kind:
            # 没写事务类型时按阶段反推，避免旧日志/手写日志被当成未知事务卡住
            if stage in ("staged", "copied", "registered"):
                kind = "install"
            elif stage in ("disposing", "disabled", "moved_to_trash", "moved-to-trash"):
                kind = "uninstall"
        try:
            if kind in ("install", "deploy", "copy", "upgrade"):
                _recover_install_record(record, plugins_dir, state_store, installer, summary)
            elif kind in ("uninstall", "remove", "delete"):
                _recover_uninstall_record(record, plugins_dir, state_store, installer, summary)
            else:
                # 未知事务类型也不静默卡住：保留记录待人工/后续版本处理
                record["last_error"] = f"未知事务类型：{kind!r}"
                summary["failed"].append({"op_id": record.get("op_id"), "message": record["last_error"]})
                remaining.append(record)
                continue
            summary["completed"].append(str(record.get("op_id") or record.get("plugin_id") or ""))
        except Exception as exc:  # noqa: BLE001 - 单条失败保留记录，下次可重试
            logger.warning("恢复插件事务失败：%s", record, exc_info=True)
            record["last_error"] = str(exc)
            summary["failed"].append({"op_id": record.get("op_id"), "message": str(exc)})
            remaining.append(record)

    payload["operations"] = remaining
    # 成功完成的记录已被移除；把失败/剩余记录写回（即使为空也保留结构，便于排查）
    _save_operations(ops_path, payload)
    summary["remaining"] = len(remaining)
    return summary


__all__ = [
    "OPS_VERSION",
    "load_operations",
    "begin_operation",
    "update_operation",
    "finish_operation",
    "recover_plugin_operations",
]
