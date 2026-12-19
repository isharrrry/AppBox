"""条目管理：基线清单只读，界面上的增删改落在 `config/services.local.yaml`。

`config/services.yaml` 是基线，一个字节都不改；界面新增/改过的条目按 id 覆盖基线，
`deleted` 里的 id 从基线里剔除。合并语义在这里（给界面的字典）与
`config.load_config(local_path=...)`（解析成 `ServiceSpec`）各实现一次：都是
「基线顺序 + 本地新增按写入顺序追加、同 id 本地覆盖、deleted 剔除」，改一处必须同步另一处。

写路径一律先校验后落盘：校验不过整批拒绝，绝不半写入 —— 半写入的文件会让界面
显示的和实际起停的对不上，比报错难查得多。
"""

import base64
import binascii
import re
import threading
import uuid
from pathlib import Path

import os

from .config import DEFAULT_INTERVAL_S, DEFAULT_STARTUP_TIMEOUT_S
from apphub.plugin_sdk import dump_yaml, load_yaml

# 文件头注释：落盘时原样写在 YAML 前面（safe_dump 不管注释，只能自己拼）。
HEADER = """\
# 界面新增/改过的条目按 id 覆盖基线；deleted 里的 id 从基线里剔除。
# 由部署中枢「条目管理」写入；手改请保持结构合法，改坏会让界面报错。
"""

ID_PATTERN = re.compile(r"^[a-zA-Z0-9._-]{1,64}$")
INTERVAL_RANGE_S = (1.0, 600.0)
STARTUP_TIMEOUT_RANGE_S = (10.0, 900.0)

MAX_LEGEND_BYTES = 2 * 1024 * 1024
LEGEND_MIME_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/svg+xml": ".svg",
}
LEGEND_EXT_MIME = {ext: mime for mime, ext in LEGEND_MIME_EXT.items()}
_DATA_URI = re.compile(r"^data:(?P<mime>[A-Za-z0-9.+-]+/[A-Za-z0-9.+-]+);base64,(?P<blob>[A-Za-z0-9+/=\s]+)$")

ENTRY_FIELDS = (
    "id",
    "label",
    "group",
    "note",
    "watchdog",
    "interval_s",
    "startup_timeout_s",
    "default_mode",
    "icon",
    "legend",
    "modes",
)


def _strip_id(raw) -> str:
    text = str(raw or "").strip()
    if not text:
        raise ValueError("条目 id 不能为空")
    if not ID_PATTERN.match(text):
        raise ValueError(f"id 只允许字母、数字与 . _ -，长度 1..64：{text}")
    return text


def _as_float(raw, *, field: str) -> float:
    try:
        return float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} 必须是数字：{raw!r}") from exc


def _as_bool(raw, *, field: str) -> bool:
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if text in ("true", "1", "yes"):
        return True
    if text in ("false", "0", "no", ""):
        return False
    raise ValueError(f"{field} 必须是布尔值：{raw!r}")


def _is_safe_relpath(value: str) -> bool:
    text = value.strip()
    if not text or text.startswith(("/", "\\")) or ":" in text:
        return False
    parts = [part for part in text.replace("\\", "/").split("/") if part not in ("", ".")]
    return bool(parts) and ".." not in parts


def _normalize_legend(raw, *, service_id: str) -> list[dict]:
    if raw is None:
        return []
    if isinstance(raw, dict) or not isinstance(raw, (list, tuple)):
        raise ValueError(f"{service_id}: legend 必须是列表")
    items: list[dict] = []
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"{service_id}: legend 第 {index} 项必须是映射")
        title = str(item.get("title") or "").strip()
        image = str(item.get("image") or "").strip()
        if not title or not image:
            raise ValueError(f"{service_id}: legend 第 {index} 项缺少 title 或 image")
        if not _is_safe_relpath(image):
            raise ValueError(f"{service_id}: legend 第 {index} 项的 image 必须是 config/legends/ 下的相对路径：{image}")
        items.append({"title": title, "image": image})
    return items


def _known_legend(raw) -> list[dict]:
    """从已有条目里取出合法图例项：坏项在加载时就被跳过了，改条目时也照此跳过。

    基线文件上的一个坏图例项不该让整个条目变成「改不了」——那等于把修它的路堵死。
    """
    if not isinstance(raw, (list, tuple)):
        return []
    items: list[dict] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        image = str(item.get("image") or "").strip()
        if title and image and _is_safe_relpath(image):
            items.append({"title": title, "image": image})
    return items


def _normalize_ports(raw, *, field: str) -> list[int]:
    if raw is None:
        return []
    if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)):
        raise ValueError(f"{field} 必须是端口号列表")
    ports: list[int] = []
    for item in raw:
        try:
            port = int(item)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{field} 里有非整数：{item!r}") from exc
        if not (1 <= port <= 65535):
            raise ValueError(f"{field} 里的端口越界：{port}（允许 1..65535）")
        ports.append(port)
    return ports


def _normalize_entry(raw) -> dict:
    """把一条定义规整成落盘形状；非法抛 `ValueError` 带中文原因（HTTP 层转 6014）。"""
    if not isinstance(raw, dict):
        raise ValueError("条目必须是映射（键值对）")

    service_id = _strip_id(raw.get("id"))
    label = str(raw.get("label") or "").strip()
    if not label:
        raise ValueError(f"{service_id}: label 不能为空")

    modes_raw = raw.get("modes")
    if not isinstance(modes_raw, dict) or not modes_raw:
        raise ValueError(f"{service_id}: modes 必须是非空映射")
    modes: dict[str, dict] = {}
    for key, mode_raw in modes_raw.items():
        mode_key = str(key).strip()
        if not mode_key:
            raise ValueError(f"{service_id}: modes 里有空键")
        if not isinstance(mode_raw, dict):
            raise ValueError(f"{service_id}.{mode_key}: 必须是映射")
        cwd = str(mode_raw.get("cwd") or "").strip()
        cmd = str(mode_raw.get("cmd") or "").strip()
        executable = str(mode_raw.get("executable") or "").strip()
        if not cwd:
            raise ValueError(f"{service_id}.{mode_key}: cwd 不能为空")
        if not cmd and not executable:
            raise ValueError(f"{service_id}.{mode_key}: cmd 不能为空")
        raw_args = mode_raw.get("args")
        if raw_args is not None and not isinstance(raw_args, (list, tuple)):
            raise ValueError(f"{service_id}.{mode_key}: args 必须是列表")
        env_raw = mode_raw.get("env")
        if env_raw is not None and not isinstance(env_raw, dict):
            raise ValueError(f"{service_id}.{mode_key}: env 必须是映射")
        modes[mode_key] = {
            "label": str(mode_raw.get("label") or mode_key).strip() or mode_key,
            "cwd": cwd,
            "cmd": cmd,
            "executable": executable,
            "args": [str(arg) for arg in (raw_args or [])],
            "inherit_env": _as_bool(
                mode_raw.get("inherit_env", True), field=f"{service_id}.{mode_key}.inherit_env"
            ),
            "ports": _normalize_ports(mode_raw.get("ports"), field=f"{service_id}.{mode_key}.ports"),
            "url": str(mode_raw.get("url") or "").strip(),
            "env": {str(k): str(v) for k, v in (env_raw or {}).items()},
            "ports_fixed": _as_bool(
                mode_raw.get("ports_fixed", True), field=f"{service_id}.{mode_key}.ports_fixed"
            ),
        }

    default_mode = str(raw.get("default_mode") or "").strip() or next(iter(modes))
    if default_mode not in modes:
        raise ValueError(f"{service_id}: default_mode={default_mode} 不在 modes 里")

    interval_s = _as_float(raw.get("interval_s", DEFAULT_INTERVAL_S), field=f"{service_id}.interval_s")
    low, high = INTERVAL_RANGE_S
    if not (low <= interval_s <= high):
        raise ValueError(f"{service_id}: interval_s 必须在 {low:g}..{high:g} 秒之间：{interval_s:g}")
    startup_timeout_s = _as_float(
        raw.get("startup_timeout_s", DEFAULT_STARTUP_TIMEOUT_S), field=f"{service_id}.startup_timeout_s"
    )
    low, high = STARTUP_TIMEOUT_RANGE_S
    if not (low <= startup_timeout_s <= high):
        raise ValueError(
            f"{service_id}: startup_timeout_s 必须在 {low:g}..{high:g} 秒之间：{startup_timeout_s:g}"
        )

    entry = {
        "id": service_id,
        "label": label,
        "group": str(raw.get("group") or "未分组").strip() or "未分组",
        "note": str(raw.get("note") or "").strip(),
        "watchdog": _as_bool(raw.get("watchdog", False), field=f"{service_id}.watchdog"),
        "interval_s": interval_s,
        "startup_timeout_s": startup_timeout_s,
        "default_mode": default_mode,
        "icon": str(raw.get("icon") or "").strip(),
        "legend": _normalize_legend(raw.get("legend"), service_id=service_id),
        "modes": modes,
    }
    # 不认识的字段原样保留：导出的基线条目再导入时不该丢字段。
    entry.update({key: value for key, value in raw.items() if key not in ENTRY_FIELDS})
    return entry


def _present_entry(entry: dict, *, origin: str = "") -> dict:
    """给界面/导出看的形状：缺省补齐、类型收顺；坏值不抛错（读路径不能把界面卡死）。"""
    modes_raw = entry.get("modes") if isinstance(entry.get("modes"), dict) else {}
    modes: dict[str, dict] = {}
    for key, mode_raw in modes_raw.items():
        mode = mode_raw if isinstance(mode_raw, dict) else {}
        mode_key = str(key)
        ports_raw = mode.get("ports")
        modes[mode_key] = {
            # 前端 `draftFromDef` 用 `Object.values(def.modes)` 取方式、读 `mode.key`：
            # 这里必须回填 key，否则编辑起停方式会把方式名写成 undefined。
            "key": mode_key,
            "label": str(mode.get("label") or mode_key),
            "cwd": str(mode.get("cwd") or ""),
            "cmd": str(mode.get("cmd") or ""),
            "executable": str(mode.get("executable") or ""),
            "args": [str(arg) for arg in (mode.get("args") or [])]
            if isinstance(mode.get("args"), (list, tuple))
            else [],
            "inherit_env": bool(mode.get("inherit_env", True)),
            "ports": list(ports_raw) if isinstance(ports_raw, (list, tuple)) else [],
            "url": str(mode.get("url") or ""),
            "env": {str(k): str(v) for k, v in (mode.get("env") or {}).items()}
            if isinstance(mode.get("env"), dict)
            else {},
            "ports_fixed": bool(mode.get("ports_fixed", True)),
        }
    legend = entry.get("legend") if isinstance(entry.get("legend"), list) else []
    presented = {
        "id": str(entry.get("id") or ""),
        "label": str(entry.get("label") or entry.get("id") or ""),
        "group": str(entry.get("group") or "未分组"),
        "note": str(entry.get("note") or ""),
        "watchdog": bool(entry.get("watchdog", False)),
        "interval_s": _safe_float(entry.get("interval_s"), DEFAULT_INTERVAL_S),
        "startup_timeout_s": _safe_float(entry.get("startup_timeout_s"), DEFAULT_STARTUP_TIMEOUT_S),
        "default_mode": str(entry.get("default_mode") or next(iter(modes), "")),
        "icon": str(entry.get("icon") or ""),
        "legend": [
            {"title": str(item.get("title") or ""), "image": str(item.get("image") or "")}
            for item in legend
            if isinstance(item, dict) and item.get("title") and item.get("image")
        ],
        "modes": modes,
    }
    presented.update({key: value for key, value in entry.items() if key not in ENTRY_FIELDS})
    if origin:
        presented["origin"] = origin
    return presented


def _safe_float(raw, fallback: float) -> float:
    try:
        return float(raw)
    except (TypeError, ValueError):
        return fallback


def _merge_entries(baseline: list[dict], local: list[dict], deleted: list[str]) -> list[dict]:
    """基线顺序在前，本地新增按写入顺序追加；同 id 本地覆盖，deleted 剔除。"""
    overrides = {str(item.get("id")): item for item in local}
    removed = set(deleted)
    merged: list[dict] = []
    seen: set[str] = set()
    for entry in baseline:
        service_id = str(entry.get("id"))
        if service_id in removed:
            continue
        merged.append(overrides.get(service_id, entry))
        seen.add(service_id)
    for entry in local:
        service_id = str(entry.get("id"))
        if service_id in removed or service_id in seen:
            continue
        merged.append(entry)
        seen.add(service_id)
    return merged


def _find_entry(baseline: list[dict], local: list[dict], service_id: str) -> dict:
    for item in local:
        if str(item.get("id")) == service_id:
            return item
    for item in baseline:
        if str(item.get("id")) == service_id:
            return item
    raise ValueError(f"清单里没有条目：{service_id}")


def _current_entry(baseline: list[dict], local: list[dict], service_id: str) -> dict:
    entry = dict(_find_entry(baseline, local, service_id))
    entry["legend"] = _known_legend(entry.get("legend"))
    return entry


def _upsert(entries: list[dict], entry: dict) -> list[dict]:
    service_id = str(entry.get("id"))
    replaced = False
    result: list[dict] = []
    for item in entries:
        if str(item.get("id")) == service_id:
            result.append(entry)
            replaced = True
        else:
            result.append(item)
    if not replaced:
        result.append(entry)
    return result


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        result.append(item)
    return result


def _decode_data_uri(value) -> tuple[str, bytes]:
    text = str(value or "").strip()
    if not text:
        raise ValueError("缺少图片数据（image_data）")
    match = _DATA_URI.match(text)
    if match is None:
        raise ValueError("image_data 必须是 data URI 形式：data:image/png;base64,...")
    mime = match.group("mime").lower()
    if mime not in LEGEND_MIME_EXT:
        raise ValueError(f"不支持的图片类型：{mime}（只收 png / jpeg / webp / svg+xml）")
    try:
        blob = base64.b64decode(match.group("blob"), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"图片 base64 解不开：{exc}") from exc
    if not blob:
        raise ValueError("图片内容为空")
    return mime, blob


class ServiceStore:
    """基线与界面改动的合并视图 + 落盘。

    图例图片落在 `<local_path 所在目录>/legends/<service_id>/<uuid>.<ext>`，
    条目里只存相对 `config/legends/` 的路径。
    """

    def __init__(self, baseline_path: Path, local_path: Path) -> None:
        self._baseline_path = Path(baseline_path)
        self._local_path = Path(local_path)
        self._legends_root = self._local_path.parent / "legends"
        self._lock = threading.Lock()
        # 解析缓存：(基线文件签名, 本地文件签名, 基线, 本地, 删除表)。
        # 读路径（界面刷新、列表导出）占绝大多数；没改文件时不反复读盘解析 YAML。
        self._cache: tuple | None = None
        self._revision = 0

    def revision(self) -> int:
        """写路径每落盘一次加一；供组合根判断「热重载是否真的需要重新解析」。"""
        with self._lock:
            return self._revision

    def cache_token(self) -> tuple:
        """(写修订号, 基线签名, 本地签名)：任一变化都意味着要重新生成 ConsoleConfig。"""
        with self._lock:
            return (self._revision, self._file_sig(self._baseline_path), self._file_sig(self._local_path))

    @staticmethod
    def _file_sig(path: Path):
        try:
            st = path.stat()
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    # ------------------------------------------------------------- 读

    def snapshot(self) -> dict:
        """给界面看的：基线条目、本地覆盖、被删的，三份分开列，另给合并后的生效清单。"""
        with self._lock:
            baseline = self._read_baseline()
            local, deleted = self._read_local()
            local_ids = {str(item.get("id")) for item in local}
            services = []
            for entry in _merge_entries(baseline, local, deleted):
                origin = "local" if str(entry.get("id")) in local_ids else "baseline"
                services.append(_present_entry(entry, origin=origin))
            return {
                "services": services,
                "baseline": [_present_entry(entry, origin="baseline") for entry in baseline],
                "local": [_present_entry(entry, origin="local") for entry in local],
                "deleted": list(deleted),
                "baseline_count": len(baseline),
                "local_count": len(local),
                "deleted_count": len(deleted),
            }

    def export_payload(self, *, group: str = "") -> dict:
        """整组/全部导出：导出的是**生效定义**（基线 + 本地改动合并后），不是只有改动。

        不带时间戳等易变字段，导出 → 导入 → 再导出必须逐字段相同。
        """
        group = str(group or "").strip()
        with self._lock:
            baseline = self._read_baseline()
            local, deleted = self._read_local()
            services = [_present_entry(entry) for entry in _merge_entries(baseline, local, deleted)]
            if group:
                services = [entry for entry in services if entry["group"] == group]
            return {
                "version": 1,
                "group": group,
                "services": services,
                # 被删的条目已经不在任何分组里，分组导出时给出它们没有意义（导入方会把它们删掉）。
                "deleted": [] if group else list(deleted),
            }

    def legend_file(self, service_id: str, filename: str) -> tuple[bytes, str]:
        """读一张图例图片；路径越界或不存在分别抛 `ValueError` / `FileNotFoundError`。"""
        for label, part in (("service_id", service_id), ("filename", filename)):
            text = str(part or "")
            if not text or text in (".", "..") or "/" in text or "\\" in text or ":" in text:
                raise ValueError(f"{label} 不合法：{text!r}")

        root = self._legends_root.resolve()
        target = (root / str(service_id) / str(filename)).resolve()
        if root != target.parent and root not in target.parents:
            raise ValueError(f"图例路径越界：{service_id}/{filename}")
        if not target.is_file():
            raise FileNotFoundError(f"图例文件不存在：{service_id}/{filename}")
        media_type = LEGEND_EXT_MIME.get(target.suffix.lower(), "application/octet-stream")
        return target.read_bytes(), media_type

    # ------------------------------------------------------------- 写

    def create(self, payload: dict) -> dict:
        """新建条目：写成本地覆盖；id 不能与基线或本地重复。"""
        entry = _normalize_entry(payload)
        service_id = entry["id"]
        with self._lock:
            baseline = self._read_baseline()
            local, deleted = self._read_local()
            if service_id in {str(item.get("id")) for item in baseline} or service_id in {
                str(item.get("id")) for item in local
            }:
                raise ValueError(f"条目 id 已存在（基线或本地改动里都有）：{service_id}")
            local = _upsert(local, entry)
            # 只被本地新建过、又被删掉的 id 不该留在 deleted 里挡住重建。
            deleted = [item for item in deleted if item != service_id]
            self._write_local(local, deleted)
            return {
                "created": _present_entry(entry, origin="local"),
                "baseline_count": len(baseline),
                "local_count": len(local),
                "deleted": list(deleted),
            }

    def update(self, service_id: str, payload: dict) -> dict:
        """改条目：只覆盖给了的字段；`modes` / `legend` 整体替换（不深合并）。"""
        service_id = _strip_id(service_id)
        if not isinstance(payload, dict):
            raise ValueError("修改内容必须是映射（键值对）")
        given_id = str(payload.get("id") or "").strip()
        if given_id and given_id != service_id:
            raise ValueError(f"不允许改 id：{service_id} → {given_id}")
        with self._lock:
            baseline = self._read_baseline()
            local, deleted = self._read_local()
            current = _current_entry(baseline, local, service_id)
            patch = {key: value for key, value in payload.items() if key != "id"}
            entry = _normalize_entry({**current, **patch})
            local = _upsert(local, entry)
            # 改一个被删掉的条目 = 恢复它，deleted 里必须去掉，否则改了也看不见。
            deleted = [item for item in deleted if item != service_id]
            self._write_local(local, deleted)
            return {
                "updated": _present_entry(entry, origin="local"),
                "baseline_count": len(baseline),
                "local_count": len(local),
                "deleted": list(deleted),
            }

    def delete(self, service_id: str) -> dict:
        """删条目：id 进 deleted，本地覆盖里若有它一并删掉。"""
        service_id = _strip_id(service_id)
        with self._lock:
            baseline = self._read_baseline()
            local, deleted = self._read_local()
            known = {str(item.get("id")) for item in baseline} | {str(item.get("id")) for item in local}
            if service_id not in known:
                raise ValueError(f"清单里没有条目：{service_id}")
            local = [item for item in local if str(item.get("id")) != service_id]
            if service_id not in deleted:
                deleted.append(service_id)
            self._write_local(local, deleted)
            return {
                "deleted": service_id,
                "deleted_ids": list(deleted),
                "baseline_count": len(baseline),
                "local_count": len(local),
            }

    def import_payload(self, payload: dict, *, mode: str = "merge") -> dict:
        """导入。`merge` 按 id 覆盖，`replace` 先清空本地覆盖再写入。

        一条定义非法就整批拒绝（不半写入）；只有「不是映射」和「id 在导入内容里重复」
        这两种可以跳过的情形进 `skipped`。
        """
        if mode not in ("merge", "replace"):
            raise ValueError(f"不支持的导入方式：{mode}（只认 merge / replace）")
        if not isinstance(payload, dict):
            raise ValueError("导入内容必须是映射（含 services 列表）")
        raw_services = payload.get("services")
        raw_services = [] if raw_services is None else raw_services
        if not isinstance(raw_services, list):
            raise ValueError("导入内容的 services 必须是列表")
        raw_deleted = payload.get("deleted")
        raw_deleted = [] if raw_deleted is None else raw_deleted
        if not isinstance(raw_deleted, list):
            raise ValueError("导入内容的 deleted 必须是列表")

        imported: list[dict] = []
        skipped: list[str] = []
        seen: set[str] = set()
        for index, item in enumerate(raw_services, start=1):
            if not isinstance(item, dict):
                skipped.append(f"第 {index} 项不是映射，已跳过")
                continue
            entry = _normalize_entry(item)
            if entry["id"] in seen:
                skipped.append(f"id 重复，已跳过：{entry['id']}")
                continue
            seen.add(entry["id"])
            imported.append(entry)
        incoming_deleted = _dedupe([str(item).strip() for item in raw_deleted if str(item).strip()])

        with self._lock:
            baseline = self._read_baseline()
            local, deleted = self._read_local()
            baseline_ids = {str(item.get("id")) for item in baseline}
            created = [entry["id"] for entry in imported if entry["id"] not in baseline_ids]
            updated = [entry["id"] for entry in imported if entry["id"] in baseline_ids]

            if mode == "merge":
                order = _dedupe([str(item.get("id")) for item in local])
                overrides = {str(item.get("id")): item for item in local}
                for entry in imported:
                    if entry["id"] not in order:
                        order.append(entry["id"])
                    overrides[entry["id"]] = entry
                merged_local = [overrides[service_id] for service_id in order]
                # 导入一条被删过的条目 = 恢复它（与 update 一致），否则写进去了却仍被 deleted 藏着。
                imported_ids = {entry["id"] for entry in imported}
                restored = [item for item in deleted if item not in imported_ids]
                merged_deleted = _dedupe(restored + incoming_deleted)
            else:
                merged_local = list(imported)
                merged_deleted = incoming_deleted

            self._write_local(merged_local, merged_deleted)
            return {
                "created": created,
                "updated": updated,
                "skipped": skipped,
                "mode": mode,
                "baseline_count": len(baseline),
                "local_count": len(merged_local),
                "deleted_ids": list(merged_deleted),
            }

    # ------------------------------------------------------------- 图例

    def add_legend(self, service_id: str, payload: dict) -> dict:
        """上传一张图例：图片落 `legends/<id>/<uuid>.<ext>`，条目里记相对路径。"""
        service_id = _strip_id(service_id)
        body = payload if isinstance(payload, dict) else {}
        title = str(body.get("title") or "").strip()
        if not title:
            raise ValueError("图例标题不能为空")
        mime, blob = _decode_data_uri(body.get("image_data"))
        if len(blob) > MAX_LEGEND_BYTES:
            raise ValueError(
                f"图例图片超过 {MAX_LEGEND_BYTES // (1024 * 1024)} MB：{len(blob)} 字节"
            )

        with self._lock:
            baseline = self._read_baseline()
            local, deleted = self._read_local()
            current = _current_entry(baseline, local, service_id)
            filename = f"{uuid.uuid4().hex}{LEGEND_MIME_EXT[mime]}"
            folder = self._legends_root / service_id
            folder.mkdir(parents=True, exist_ok=True)
            (folder / filename).write_bytes(blob)

            image = f"{service_id}/{filename}"
            legend = list(current["legend"])
            legend.append({"title": title, "image": image})
            entry = _normalize_entry({**current, "legend": legend})
            local = _upsert(local, entry)
            deleted = [item for item in deleted if item != service_id]
            self._write_local(local, deleted)
            return {
                "service_id": service_id,
                "image": image,
                "title": title,
                "legend": list(entry["legend"]),
                "local_count": len(local),
            }

    def delete_legend(self, service_id: str, index: int) -> dict:
        """删一条图例（按下标），**连图片文件一起删**。

        图片是随条目上传的附件，没有「复用」这回事：留着只会让 `config/legends/` 无限长大，
        而界面上再也看不到它。文件删失败（被占用/权限）不算删条目失败——条目里的引用已经摘掉，
        下次启动的清理也扫不到它，如实回一句就行。
        """
        service_id = _strip_id(service_id)
        try:
            position = int(index)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"图例序号必须是整数：{index!r}") from exc

        with self._lock:
            baseline = self._read_baseline()
            local, deleted = self._read_local()
            current = _current_entry(baseline, local, service_id)
            legend = list(current["legend"])
            if not (0 <= position < len(legend)):
                raise ValueError(f"图例序号越界：{position}（共 {len(legend)} 条）")
            removed = legend.pop(position)
            entry = _normalize_entry({**current, "legend": legend})
            local = _upsert(local, entry)
            deleted = [item for item in deleted if item != service_id]
            self._write_local(local, deleted)
            image_removed = self._remove_legend_file(removed.get("image", ""))
            return {
                "service_id": service_id,
                "removed": removed,
                "legend": list(entry["legend"]),
                "local_count": len(local),
                "image_removed": image_removed,
            }

    # ------------------------------------------------------------- 文件

    def _remove_legend_file(self, image: str) -> bool:
        """删掉一张图例的图片文件；路径不合法或文件已不在都算「没删」。"""
        text = str(image or "").strip().replace("\\", "/")
        if not _is_safe_relpath(text):
            return False
        root = self._legends_root.resolve()
        target = (root / text).resolve()
        if target.parent != root and root not in target.parents:
            return False
        try:
            target.unlink()
            return True
        except OSError:
            return False

    def _read_baseline(self) -> list[dict]:
        baseline, _, _ = self._load_cached()
        return list(baseline)

    def _parse_baseline(self) -> list[dict]:
        try:
            raw = load_yaml(self._baseline_path.read_text(encoding="utf-8"))
        except OSError as exc:
            raise ValueError(f"读不到基线清单：{self._baseline_path}（{exc}）") from exc
        except Exception as exc:
            raise ValueError(f"基线清单不是合法 YAML：{self._baseline_path}（{exc}）") from exc
        if not isinstance(raw, dict):
            raise ValueError(f"基线清单不可解析：{self._baseline_path}")
        entries = raw.get("services")
        if not isinstance(entries, list):
            raise ValueError(f"基线清单的 services 必须是列表：{self._baseline_path}")
        return [item for item in entries if isinstance(item, dict)]

    def _read_local(self) -> tuple[list[dict], list[str]]:
        _, local, deleted = self._load_cached()
        return list(local), list(deleted)

    def _load_cached(self) -> tuple[list[dict], list[dict], list[str]]:
        sig_b = self._file_sig(self._baseline_path)
        sig_l = self._file_sig(self._local_path)
        if self._cache is not None and self._cache[0] == sig_b and self._cache[1] == sig_l:
            return self._cache[2], self._cache[3], self._cache[4]
        baseline = self._parse_baseline()
        local, deleted = self._parse_local()
        self._cache = (sig_b, sig_l, baseline, local, deleted)
        return baseline, local, deleted

    def _parse_local(self) -> tuple[list[dict], list[str]]:
        """读界面改动。读不懂就报错而不是当空——当空会在下次写入时把用户手改的内容冲掉。"""
        if not self._local_path.is_file():
            return [], []
        try:
            raw = load_yaml(self._local_path.read_text(encoding="utf-8"))
        except OSError as exc:
            raise ValueError(f"读不到本地改动文件：{self._local_path}（{exc}）") from exc
        except Exception as exc:
            raise ValueError(f"本地改动文件不是合法 YAML：{self._local_path}（{exc}）") from exc
        if raw is None:
            return [], []
        if not isinstance(raw, dict):
            raise ValueError(f"本地改动文件必须是映射：{self._local_path}")
        entries = raw.get("services")
        deleted = raw.get("deleted")
        entries = [] if entries is None else entries
        deleted = [] if deleted is None else deleted
        if not isinstance(entries, list):
            raise ValueError(f"本地改动文件的 services 必须是列表：{self._local_path}")
        if not isinstance(deleted, list):
            raise ValueError(f"本地改动文件的 deleted 必须是列表：{self._local_path}")
        return (
            [item for item in entries if isinstance(item, dict)],
            _dedupe([str(item).strip() for item in deleted if str(item).strip()]),
        )

    def _write_local(self, entries: list[dict], deleted: list[str]) -> None:
        payload = {"services": [dict(entry) for entry in entries], "deleted": list(deleted)}
        body = dump_yaml(payload)
        self._local_path.parent.mkdir(parents=True, exist_ok=True)
        staging = self._local_path.with_name(self._local_path.name + ".tmp")
        staging.write_text(HEADER + body, encoding="utf-8")
        os.replace(staging, self._local_path)
        self._cache = None
        self._revision += 1
