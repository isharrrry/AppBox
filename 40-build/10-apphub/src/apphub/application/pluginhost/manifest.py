"""`manifest.json` 解析与严格校验（§4.2 字段表）。

校验失败统一抛 `AppError(6027)`；核心槽违规抛 `AppError(6030)`。
纯逻辑：不做 IO 之外的副作用；`check_entry_files=True` 时才检查入口文件存在。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from apphub.application.pluginhost import model as M
from apphub.application.shared.errors import (
    CODE_PLUGIN_CONFLICT,
    CODE_PLUGIN_MANIFEST,
    AppError,
)

_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def _bad(message: str, field: str = "manifest") -> AppError:
    return AppError(CODE_PLUGIN_MANIFEST, f"插件清单不合法：{message}", field=field)


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _require_str(raw: dict, key: str, *, max_len: int = 0) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        raise _bad(f"字段 {key} 必须是非空字符串", key)
    if max_len and len(value) > max_len:
        raise _bad(f"字段 {key} 长度不能超过 {max_len}", key)
    return value


def _safe_rel_path(value: str, field: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise _bad(f"{field} 不能为空", field)
    if "\x00" in text or _DRIVE_RE.match(text) or text.startswith(("/", "\\")):
        raise _bad(f"{field} 不许使用绝对路径或盘符：{text}", field)
    normalized = text.replace("\\", "/")
    parts = normalized.split("/")
    if any(part in ("", "..") for part in parts):
        raise _bad(f"{field} 不许包含 .. 或空段：{text}", field)
    return normalized


def _inside(root: Path, rel: str) -> Path:
    candidate = (root / rel).resolve()
    try:
        candidate.relative_to(root.resolve())
    except ValueError as exc:
        raise _bad(f"路径越出插件包：{rel}") from exc
    return candidate


def _validate_nav(items) -> list[M.NavContribution]:
    if not isinstance(items, list):
        raise _bad("contributes.nav 必须是数组", "contributes.nav")
    out: list[M.NavContribution] = []
    for index, item in enumerate(items):
        where = f"contributes.nav[{index}]"
        if not isinstance(item, dict):
            raise _bad(f"{where} 必须是对象", where)
        allowed = {"path", "label", "icon", "group", "order", "visibleWhen"}
        unknown = set(item) - allowed
        if unknown:
            raise _bad(f"{where} 含未知键：{sorted(unknown)}", where)
        path = _require_str(item, "path")
        if not path.startswith("/") or path == "/settings":
            raise _bad(f"{where}.path 必须是以 / 开头且不得占用 /settings", f"{where}.path")
        label = _require_str(item, "label", max_len=40)
        icon = item.get("icon", "")
        group = item.get("group", "")
        if not isinstance(icon, str) or not isinstance(group, str):
            raise _bad(f"{where}.icon/group 必须是字符串", where)
        order = item.get("order", 100)
        if not _is_number(order):
            raise _bad(f"{where}.order 必须是数字", f"{where}.order")
        visible_when = ""
        raw_vw = item.get("visibleWhen")
        if raw_vw is not None:
            if not isinstance(raw_vw, dict) or set(raw_vw) != {"capability"}:
                raise _bad(f"{where}.visibleWhen 必须是 {{capability: FQN}}", f"{where}.visibleWhen")
            cap = raw_vw.get("capability")
            if not isinstance(cap, str) or not _valid_fqn(cap):
                raise _bad(f"{where}.visibleWhen.capability 不是合法 FQN：{cap!r}", f"{where}.visibleWhen")
            visible_when = cap
        out.append(
            M.NavContribution(
                path=path, label=label, icon=icon, group=group, order=float(order), visible_when=visible_when
            )
        )
    return out


def _validate_routes(items) -> list[M.RouteContribution]:
    if not isinstance(items, list):
        raise _bad("contributes.routes 必须是数组", "contributes.routes")
    out: list[M.RouteContribution] = []
    for index, item in enumerate(items):
        where = f"contributes.routes[{index}]"
        if not isinstance(item, dict):
            raise _bad(f"{where} 必须是对象", where)
        allowed = {"path", "title", "keywords", "mode", "componentExport", "keepAlive", "replaces"}
        unknown = set(item) - allowed
        if unknown:
            raise _bad(f"{where} 含未知键：{sorted(unknown)}", where)
        path = _require_str(item, "path")
        if not path.startswith("/") or path == "/settings":
            raise _bad(f"{where}.path 必须是以 / 开头且不得占用 /settings", f"{where}.path")
        title = _require_str(item, "title", max_len=40)
        keywords_raw = item.get("keywords", [])
        if isinstance(keywords_raw, str):
            keywords = (keywords_raw,)
        elif isinstance(keywords_raw, list) and all(isinstance(k, str) for k in keywords_raw):
            keywords = tuple(keywords_raw)
        else:
            raise _bad(f"{where}.keywords 必须是字符串数组", f"{where}.keywords")
        mode = item.get("mode", "component")
        if mode not in M.ENTRY_MODES:
            raise _bad(f"{where}.mode 只能是 component/mount", f"{where}.mode")
        component_export = item.get("componentExport", M.MODE_DEFAULT_EXPORT[mode])
        if not isinstance(component_export, str) or not component_export.strip():
            raise _bad(f"{where}.componentExport 必须是非空字符串", f"{where}.componentExport")
        keep_alive = item.get("keepAlive", False)
        if not isinstance(keep_alive, bool):
            raise _bad(f"{where}.keepAlive 必须是布尔值", f"{where}.keepAlive")
        replaces = item.get("replaces", "")
        if not isinstance(replaces, str):
            raise _bad(f"{where}.replaces 必须是字符串", f"{where}.replaces")
        if replaces and (not replaces.startswith("/") or replaces == "/settings"):
            raise _bad(f"{where}.replaces 必须是目标路由路径（以 / 开头）", f"{where}.replaces")
        out.append(
            M.RouteContribution(
                path=path,
                title=title,
                keywords=keywords,
                mode=mode,
                component_export=component_export,
                keep_alive=keep_alive,
                replaces=replaces,
            )
        )
    return out


def _validate_settings_tabs(items, plugin_id: str) -> list[M.SettingsTabContribution]:
    if not isinstance(items, list):
        raise _bad("contributes.settingsTabs 必须是数组", "contributes.settingsTabs")
    if len(items) > 1:
        raise _bad("每个插件最多声明 1 个 settingsTabs 项", "contributes.settingsTabs")
    out: list[M.SettingsTabContribution] = []
    for index, item in enumerate(items):
        where = f"contributes.settingsTabs[{index}]"
        if not isinstance(item, dict):
            raise _bad(f"{where} 必须是对象", where)
        allowed = {"id", "title", "icon", "order", "mode", "componentExport", "schema"}
        unknown = set(item) - allowed
        if unknown:
            raise _bad(f"{where} 含未知键：{sorted(unknown)}", where)
        tab_id = _require_str(item, "id")
        if tab_id != plugin_id:
            raise _bad(f"{where}.id 必须等于插件 id（{plugin_id}）", f"{where}.id")
        title = _require_str(item, "title", max_len=40)
        icon = item.get("icon", "")
        if not isinstance(icon, str):
            raise _bad(f"{where}.icon 必须是字符串", f"{where}.icon")
        order = item.get("order", 100)
        if not _is_number(order):
            raise _bad(f"{where}.order 必须是数字", f"{where}.order")
        mode = item.get("mode", "component")
        if mode not in M.ENTRY_MODES:
            raise _bad(f"{where}.mode 只能是 component/mount", f"{where}.mode")
        component_export = item.get("componentExport", "")
        if component_export is None:
            component_export = ""
        if not isinstance(component_export, str):
            raise _bad(f"{where}.componentExport 必须是字符串", f"{where}.componentExport")
        schema = item.get("schema")
        if schema is not None and not isinstance(schema, dict):
            raise _bad(f"{where}.schema 必须是对象", f"{where}.schema")
        if not component_export and schema is None:
            raise _bad(f"{where} 至少要给 componentExport 或 schema", where)
        if component_export and mode == "component" and not component_export.strip():
            raise _bad(f"{where}.componentExport 不能为空白", where)
        out.append(
            M.SettingsTabContribution(
                id=tab_id,
                title=title,
                icon=icon,
                order=float(order),
                mode=mode,
                component_export=component_export,
                schema=schema,
            )
        )
    return out


def _validate_slots(items) -> list[M.SlotContribution]:
    if not isinstance(items, list):
        raise _bad("contributes.slots 必须是数组", "contributes.slots")
    out: list[M.SlotContribution] = []
    for index, item in enumerate(items):
        where = f"contributes.slots[{index}]"
        if not isinstance(item, dict):
            raise _bad(f"{where} 必须是对象", where)
        allowed = {"slot", "mode", "priority", "entryMode", "componentExport"}
        unknown = set(item) - allowed
        if unknown:
            raise _bad(f"{where} 含未知键：{sorted(unknown)}", where)
        slot = _require_str(item, "slot")
        if slot not in M.KNOWN_SLOTS:
            raise _bad(f"{where}.slot 不在宿主已登记槽位表内：{slot}", f"{where}.slot")
        mode = _require_str(item, "mode")
        if mode not in M.SLOT_MODES:
            raise _bad(f"{where}.mode 只能是 {'/'.join(M.SLOT_MODES)}", f"{where}.mode")
        if mode in ("replace", "block", "hide") and slot in M.CORE_SLOTS:
            raise AppError(
                CODE_PLUGIN_CONFLICT,
                f"核心槽 {slot} 禁止使用 {mode}（只允许 append/prepend）",
                field=f"{where}.mode",
            )
        priority = item.get("priority", 100)
        if not _is_number(priority):
            raise _bad(f"{where}.priority 必须是数字", f"{where}.priority")
        entry_mode = item.get("entryMode", "component")
        if entry_mode not in M.ENTRY_MODES:
            raise _bad(f"{where}.entryMode 只能是 component/mount", f"{where}.entryMode")
        component_export = item.get("componentExport", M.MODE_DEFAULT_EXPORT[entry_mode])
        if mode == "hide":
            component_export = ""
        elif not isinstance(component_export, str) or not component_export.strip():
            raise _bad(f"{where}.componentExport 必须是非空字符串", f"{where}.componentExport")
        out.append(
            M.SlotContribution(
                slot=slot,
                mode=mode,
                priority=float(priority),
                entry_mode=entry_mode,
                component_export=str(component_export),
            )
        )
    return out


def _validate_capabilities(items, plugin_id: str) -> list[M.CapabilityContribution]:
    if not isinstance(items, list):
        raise _bad("contributes.capabilities 必须是数组", "contributes.capabilities")
    out: list[M.CapabilityContribution] = []
    seen: set[str] = set()
    for index, item in enumerate(items):
        where = f"contributes.capabilities[{index}]"
        if not isinstance(item, dict):
            raise _bad(f"{where} 必须是对象", where)
        allowed = {"object", "action", "title", "description", "dangerous"}
        unknown = set(item) - allowed
        if unknown:
            raise _bad(f"{where} 含未知键（capability 不含 surface/entry）：{sorted(unknown)}", where)
        obj = _require_str(item, "object")
        action = _require_str(item, "action")
        if not M.CAPABILITY_PART_RE.match(obj) or not M.CAPABILITY_PART_RE.match(action):
            raise _bad(
                f"{where} 的 object/action 不匹配 ^[a-z0-9]+([-.][a-z0-9]+)*$：{obj}.{action}",
                where,
            )
        title = item.get("title", "")
        description = item.get("description", "")
        if not isinstance(title, str) or not isinstance(description, str):
            raise _bad(f"{where}.title/description 必须是字符串", where)
        dangerous = item.get("dangerous", False)
        if not isinstance(dangerous, bool):
            raise _bad(f"{where}.dangerous 必须是布尔值", f"{where}.dangerous")
        key = f"{obj}.{action}"
        if key in seen:
            raise _bad(f"同一插件 capability 重复：{key}", where)
        seen.add(key)
        # 同时验证完整 FQN 语法（apphub:<pluginId>:<object>.<action>）
        if not _valid_fqn(f"apphub:{plugin_id}:{key}"):
            raise _bad(f"capability FQN 不合法：apphub:{plugin_id}:{key}", where)
        out.append(
            M.CapabilityContribution(
                object=obj, action=action, title=title, description=description, dangerous=dangerous
            )
        )
    return out


def _valid_fqn(fqn: str) -> bool:
    if not isinstance(fqn, str):
        return False
    parts = fqn.split(":")
    if len(parts) != 3 or parts[0] != "apphub":
        return False
    plugin_id, tail = parts[1], parts[2]
    if not M.PLUGIN_ID_RE.match(plugin_id) or len(plugin_id) > 64:
        return False
    if tail.count(".") != 1:
        return False
    obj, action = tail.split(".", 1)
    return bool(M.CAPABILITY_PART_RE.match(obj) and M.CAPABILITY_PART_RE.match(action))


def parse_manifest(
    raw: object,
    *,
    dir_name: str | None = None,
    package_dir: Path | None = None,
    check_entry_files: bool = True,
) -> M.PluginManifest:
    """校验并构造 `PluginManifest`；`dir_name` 给了就核对 `<id>@<version>`。"""
    if not isinstance(raw, dict):
        raise _bad("根必须是 JSON 对象")
    schema = raw.get("schema")
    # 严格按 §4.2：schema 必须是 int 且等于 1；bool 与 float（1.0）都不算整数。
    if isinstance(schema, bool) or not isinstance(schema, int) or schema != M.PLUGIN_MANIFEST_SCHEMA:
        raise _bad(f"schema 必须是 1（收到 {schema!r}）", "schema")
    plugin_id = _require_str(raw, "id", max_len=64)
    if not M.PLUGIN_ID_RE.match(plugin_id):
        raise _bad(f"id 不匹配 ^[a-z][a-z0-9]*(-[a-z0-9]+)*$：{plugin_id}", "id")
    name = _require_str(raw, "name", max_len=40)
    version = _require_str(raw, "version")
    if not M.SEMVER_RE.match(version):
        raise _bad(f"version 必须是 semver x.y.z（可带 -pre.N）：{version}", "version")
    api_version = _require_str(raw, "apiVersion")
    if not api_version.strip().split(".")[0].isdigit():
        raise _bad(f"apiVersion 必须以主版本号开头：{api_version}", "apiVersion")

    entries_raw = raw.get("entries")
    if not isinstance(entries_raw, dict) or not entries_raw:
        raise _bad("entries 必须是非空对象", "entries")
    unknown_entries = set(entries_raw) - {"python", "web"}
    if unknown_entries:
        raise _bad(f"entries 含未知键：{sorted(unknown_entries)}", "entries")
    entries: dict[str, str] = {}
    root = package_dir.resolve() if package_dir is not None else None
    for key in ("python", "web"):
        if key not in entries_raw or entries_raw[key] is None:
            continue
        rel = _safe_rel_path(entries_raw[key], f"entries.{key}")
        if key == "python" and not (rel.startswith("py/") and rel.endswith(".py")):
            raise _bad(f"entries.python 必须是 py/<pkg>/plugin.py 形式：{rel}", "entries.python")
        if key == "web" and not rel.startswith("web/"):
            raise _bad(f"entries.web 必须在 web/ 子树内：{rel}", "entries.web")
        if root is not None:
            candidate = _inside(root, rel)
            if check_entry_files and not candidate.is_file():
                raise _bad(f"entries.{key} 指向的文件不存在：{rel}", f"entries.{key}")
        entries[key] = rel
    if not entries:
        raise _bad("entries 至少需要 python 或 web 之一", "entries")

    activation = raw.get("activation", "startup")
    if activation not in M.ACTIVATIONS:
        raise _bad(f"activation 只能是 startup/on-demand：{activation!r}", "activation")

    requires_raw = raw.get("requires", {})
    if requires_raw is None:
        requires_raw = {}
    if not isinstance(requires_raw, dict):
        raise _bad("requires 必须是对象", "requires")
    unknown_req = set(requires_raw) - {"apiVersion", "plugins"}
    if unknown_req:
        raise _bad(f"requires 含未知键：{sorted(unknown_req)}", "requires")
    requires: dict = {}
    if "apiVersion" in requires_raw:
        req_api = requires_raw["apiVersion"]
        if not isinstance(req_api, str) or not req_api.strip():
            raise _bad("requires.apiVersion 必须是非空字符串", "requires.apiVersion")
        requires["apiVersion"] = req_api
    if "plugins" in requires_raw:
        req_plugins = requires_raw["plugins"]
        if not isinstance(req_plugins, dict):
            raise _bad("requires.plugins 必须是 {pluginId: semver范围}", "requires.plugins")
        for dep_id, spec in req_plugins.items():
            if not isinstance(dep_id, str) or not M.PLUGIN_ID_RE.match(dep_id):
                raise _bad(f"requires.plugins 的依赖 id 非法：{dep_id!r}", "requires.plugins")
            if not isinstance(spec, str) or not spec.strip():
                raise _bad(f"requires.plugins[{dep_id}] 必须是版本范围字符串", "requires.plugins")
        requires["plugins"] = dict(req_plugins)

    permissions_raw = raw.get("permissions", [])
    if not isinstance(permissions_raw, list) or not all(isinstance(p, str) for p in permissions_raw):
        raise _bad("permissions 必须是字符串数组", "permissions")
    bad_perms = [p for p in permissions_raw if p not in M.PERMISSIONS]
    if bad_perms:
        raise _bad(f"permissions 含未知权限：{bad_perms}", "permissions")

    contributes_raw = raw.get("contributes", {})
    if contributes_raw is None:
        contributes_raw = {}
    if not isinstance(contributes_raw, dict):
        raise _bad("contributes 必须是对象", "contributes")
    unknown_c = set(contributes_raw) - M.CONTRIBUTES_KEYS
    if unknown_c:
        raise _bad(f"contributes 含未知键：{sorted(unknown_c)}", "contributes")
    contributes: dict = {}
    if "nav" in contributes_raw:
        contributes["nav"] = _validate_nav(contributes_raw["nav"])
    if "routes" in contributes_raw:
        contributes["routes"] = _validate_routes(contributes_raw["routes"])
    if "settingsTabs" in contributes_raw:
        contributes["settingsTabs"] = _validate_settings_tabs(contributes_raw["settingsTabs"], plugin_id)
    if "slots" in contributes_raw:
        contributes["slots"] = _validate_slots(contributes_raw["slots"])
    if "capabilities" in contributes_raw:
        contributes["capabilities"] = _validate_capabilities(contributes_raw["capabilities"], plugin_id)

    if dir_name:
        expected = f"{plugin_id}@{version}"
        if dir_name != expected:
            raise _bad(f"目录名 {dir_name} 与清单 id@version（{expected}）不一致", "dir_name")

    return M.PluginManifest(
        schema=M.PLUGIN_MANIFEST_SCHEMA,
        id=plugin_id,
        name=name,
        version=version,
        api_version=api_version,
        entries=entries,
        activation=activation,
        requires=requires,
        permissions=tuple(permissions_raw),
        contributes=contributes,
        package_dir=package_dir,
        raw=dict(raw),
    )


def load_manifest_file(
    path: Path,
    *,
    dir_name: str | None = None,
    check_entry_files: bool = True,
) -> M.PluginManifest:
    """读 `manifest.json`（所在目录即包根）。JSON 语法错误也转 6027。"""
    manifest_path = Path(path)
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise _bad(f"无法读取 manifest.json：{exc}", "manifest.json") from exc
    package_dir = manifest_path.parent
    if dir_name is None:
        dir_name = package_dir.name
    return parse_manifest(
        raw,
        dir_name=dir_name,
        package_dir=package_dir,
        check_entry_files=check_entry_files,
    )


def is_valid_fqn(fqn: str) -> bool:
    return _valid_fqn(fqn)


__all__ = ["parse_manifest", "load_manifest_file", "is_valid_fqn"]
